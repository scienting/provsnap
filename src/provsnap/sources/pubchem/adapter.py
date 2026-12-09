# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in PubChem API adapter (`PubchemAdapter`, ADR 0095, ADR 0096)."""

import datetime as dt
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from types import MappingProxyType
from typing import Final, override
from urllib.parse import quote, urlencode

import pyarrow as pa

from provsnap._core.dates import (
    Outcome,
    Precision,
    parse_window,
    public_interval,
    window_outcome,
)
from provsnap._core.errors import (
    DuplicateRecordIdError,
    InternalError,
    Origin,
    UpstreamError,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.licensing import Registry, assign_license, read_registry
from provsnap._core.model import thaw_object
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    SourceRow,
    Upstream,
    account_pubchem,
    annotation_dsn,
    dsns_of_names,
    entry_headings,
    headings_read,
    select_annotations,
    served,
)
from provsnap._core.recipe import Listed
from provsnap._core.selection import (
    HEADING_TYPES,
    AssayEntry,
    CompoundsPart,
    HeadingEntry,
    WholeHeadings,
)
from provsnap._core.values import parse_date_string
from provsnap.sources import (
    AdapterContext,
    BaseAdapter,
    Ceilings,
    ColumnRole,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap.sources.pubchem.bulk import (
    BIOACTIVITIES_TSV_URL,
    FTP_HOST,
    BioactivitySummaryRow,
    parse_bioactivities_tsv,
)
from provsnap.sources.pubchem.responses import (
    AssaySummary,
    BioactivityCompoundLink,
    BioactivityRow,
    CompoundRow,
    HeadingPage,
    RawAnnotation,
    parse_assay_csv,
    parse_assay_summaries,
    parse_compound_dates,
    parse_compound_pugview,
    parse_compounds_csv,
    parse_heading_page,
    parse_headings_list,
    parse_listkey,
    parse_source_table,
)

__all__ = [
    "ANNOTATIONS",
    "ANNOTATIONS_SCHEMA",
    "ANNOTATION_COMPOUND_LINKS",
    "ANNOTATION_COMPOUND_LINKS_SCHEMA",
    "ASSAY_BATCH_SIZE",
    "ASSAY_LISTKEY_PAGE_SIZE",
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
    "COMPOUND_BATCH_SIZE",
    "COMPOUND_DATES_URL",
    "COMPOUND_PROPERTIES",
    "COMPOUND_PROPERTY_URL",
    "FORM_CONTENT_TYPE",
    "FTP_HOST",
    "HEADINGS_LIST_URL",
    "HOST",
    "HOSTS",
    "MAX_BYTES",
    "MAX_FTP_REQUESTS",
    "MAX_REQUESTS",
    "SOURCE_TABLE_URL",
    "ListKeySlice",
    "PubchemAdapter",
    "assay_csv_url",
    "assay_listkey_url",
    "assay_summary_url",
    "compound_batch_body",
    "compound_pugview_url",
    "encode_id_part",
    "heading_page_url",
]

HOST: Final = "https://pubchem.ncbi.nlm.nih.gov"
HOSTS: Final = (HOST, FTP_HOST)

MAX_REQUESTS: Final = 500
"""Default per-host request ceiling for `pubchem` API (ADR 0095)."""

MAX_FTP_REQUESTS: Final = 500
"""Default per-host request ceiling for `ftp.ncbi.nlm.nih.gov` bulk files (ADR 0035)."""

MAX_BYTES: Final = 4 * 1024 * 1024 * 1024
"""Default byte ceiling for `pubchem` including bulk `bioactivities.tsv.gz` (4 GiB)."""

COMPOUND_BATCH_SIZE: Final = 100
"""Maximum CIDs per PUG-REST POST batch."""

ASSAY_BATCH_SIZE: Final = 100
"""Maximum AIDs per PUG-REST assay summary batch."""

ASSAY_LISTKEY_PAGE_SIZE: Final = 10_000
"""Maximum substances per PUG-REST BioAssay `listkey` slice."""

FORM_CONTENT_TYPE: Final = "application/x-www-form-urlencoded"

SOURCE_TABLE_URL: Final = f"{HOST}/rest/pug/sourcetable/all/CSV"
HEADINGS_LIST_URL: Final = f"{HOST}/rest/pug/annotations/headings/JSON"
COMPOUND_PROPERTIES: Final = (
    "MolecularFormula",
    "MolecularWeight",
    "SMILES",
    "ConnectivitySMILES",
    "InChI",
    "InChIKey",
    "ExactMass",
    "XLogP",
    "TPSA",
    "Complexity",
    "Charge",
    "HBondDonorCount",
    "HBondAcceptorCount",
    "RotatableBondCount",
    "HeavyAtomCount",
    "IUPACName",
    "MonoisotopicMass",
    "IsotopeAtomCount",
    "DefinedAtomStereoCount",
    "UndefinedAtomStereoCount",
    "DefinedBondStereoCount",
    "UndefinedBondStereoCount",
    "CovalentUnitCount",
    "Fingerprint2D",
)
COMPOUND_PROPERTY_URL: Final = (
    f"{HOST}/rest/pug/compound/cid/property/{','.join(COMPOUND_PROPERTIES)}/CSV"
)
COMPOUND_DATES_URL: Final = f"{HOST}/rest/pug/compound/cid/dates/JSON"

COMPOUNDS: Final = "pubchem.compounds"
ANNOTATIONS: Final = "pubchem.annotations"
ANNOTATION_COMPOUND_LINKS: Final = "pubchem.annotation_compound_links"
BIOACTIVITIES: Final = "pubchem.bioactivities"
BIOACTIVITY_COMPOUND_LINKS: Final = "pubchem.bioactivity_compound_links"
BIOACTIVITY_SUMMARIES: Final = "pubchem.bioactivity_summaries"
BIOACTIVITY_TARGET_LINKS: Final = "pubchem.bioactivity_target_links"

_NOT_FOUND: Final = 404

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


def encode_id_part(text: str) -> str:
    """Percent-encode a heading or target accession for a lock-v1 `_id` segment.

    Args:
        text: Raw heading or accession string.

    Returns:
        ASCII string using only RFC 3986 unreserved characters and `%XX`.
    """
    return quote(text, safe="-._~")


def heading_page_url(heading: str, heading_type: str, page: int) -> str:
    """Return the PUG-View heading annotations URL for one page.

    Args:
        heading: Exact PubChem heading string.
        heading_type: Heading type (such as `"Compound"`).
        page: One-based page number.

    Returns:
        HTTPS URL on `pubchem.ncbi.nlm.nih.gov`.
    """
    query = urlencode(
        {"heading": heading, "heading_type": heading_type, "page": page},
        quote_via=quote,
    )
    return f"{HOST}/rest/pug_view/annotations/heading/JSON?{query}"


def compound_pugview_url(cid: str) -> str:
    """Return the per-compound PUG-View JSON URL for one CID.

    Args:
        cid: Canonical CID string.

    Returns:
        HTTPS URL on `pubchem.ncbi.nlm.nih.gov`.
    """
    return f"{HOST}/rest/pug_view/data/compound/{cid}/JSON"


def compound_batch_body(cids: tuple[str, ...]) -> bytes:
    """Return the form-encoded POST body for a batch of PubChem CIDs.

    Args:
        cids: Canonical CID strings.

    Returns:
        ASCII `cid=...` bytes.
    """
    return f"cid={','.join(cids)}".encode("ascii")


def assay_summary_url(aids: tuple[str, ...]) -> str:
    """Return the PUG-REST BioAssay summary URL for a batch of AIDs.

    Args:
        aids: Canonical AID strings.

    Returns:
        HTTPS URL on `pubchem.ncbi.nlm.nih.gov`.
    """
    return f"{HOST}/rest/pug/assay/aid/{','.join(aids)}/summary/JSON"


def assay_listkey_url(aid: str) -> str:
    """Return the PUG-REST BioAssay `listkey` URL for paging large assays.

    Args:
        aid: Canonical AID string.

    Returns:
        HTTPS URL on `pubchem.ncbi.nlm.nih.gov`.
    """
    return f"{HOST}/rest/pug/assay/aid/{aid}/sids/JSON?list_return=listkey"


@dataclass(frozen=True, slots=True, kw_only=True)
class ListKeySlice:
    """One `listkey` paging slice for a large BioAssay CSV request."""

    listkey: str
    start: int = 0
    count: int = ASSAY_LISTKEY_PAGE_SIZE


def assay_csv_url(
    aid: str,
    version: int,
    revision: int,
    *,
    paging: ListKeySlice | None = None,
) -> str:
    """Return the version-pinned PUG-REST BioAssay CSV URL.

    Args:
        aid: Canonical AID string.
        version: Pinned assay version.
        revision: Pinned assay revision.
        paging: Optional `ListKeySlice` for paging assays over 10,000 rows.

    Returns:
        HTTPS URL on `pubchem.ncbi.nlm.nih.gov`.
    """
    base = f"{HOST}/rest/pug/assay/aid/{aid}/CSV?version={version}.{revision}"
    if paging is None:
        return base
    return (
        f"{base}&listkey={quote(paging.listkey, safe='')}"
        f"&listkey_start={paging.start}&listkey_count={paging.count}"
    )


def _load_shipped_registry() -> Registry:
    data = files("provsnap").joinpath("licenses", "registry.toml").read_bytes()
    registry, _ = read_registry(data)
    return registry


@dataclass(frozen=True, slots=True, kw_only=True)
class _HeadingPageTarget:
    heading: str
    heading_type: str
    page: int
    expected_total_pages: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _CompoundPugViewTarget:
    cid: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _CompoundBatchTarget:
    cids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _AssayCsvTarget:
    aid: str
    version: int
    revision: int
    emit_targets: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class _AssaySummaryOnlyTarget:
    aid: str
    version: int
    revision: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _BioactivitySummariesTarget:
    aids: tuple[str, ...]


_PlanTarget = (
    _HeadingPageTarget
    | _CompoundPugViewTarget
    | _CompoundBatchTarget
    | _AssayCsvTarget
    | _AssaySummaryOnlyTarget
    | _BioactivitySummariesTarget
)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ParsedOptions:
    whole_headings: WholeHeadings | None
    compounds_part: CompoundsPart | None
    assay_ids: tuple[str, ...] | None
    assay_filter: SourceFilter


def _parse_options(source: NormalizedSource) -> _ParsedOptions:
    raw = thaw_object(source.options)
    if not isinstance(raw, Mapping):
        msg = "pubchem normalized options must be a mapping"
        raise InternalError(msg)
    headings_raw = raw.get("headings")
    whole_headings = (
        None if headings_raw is None else WholeHeadings.model_validate(headings_raw)
    )
    compounds_raw = raw.get("compounds")
    compounds_part = (
        None if compounds_raw is None else CompoundsPart.model_validate(compounds_raw)
    )
    assays_raw = raw.get("assays")
    assay_ids: tuple[str, ...] | None = None
    assay_filter = SourceFilter(include=None, exclude=None)
    if isinstance(assays_raw, Mapping):
        req_raw = assays_raw.get("requested")
        if isinstance(req_raw, list):
            assay_ids = tuple(str(aid) for aid in req_raw)
        assay_filter = SourceFilter.model_validate(assays_raw.get("sources"))
    return _ParsedOptions(
        whole_headings=whole_headings,
        compounds_part=compounds_part,
        assay_ids=assay_ids,
        assay_filter=assay_filter,
    )


class PubchemAdapter(BaseAdapter):
    """Built-in source adapter for the PubChem API (ADR 0095, ADR 0096)."""

    id: str = "pubchem"
    hosts: tuple[str, ...] = HOSTS
    normalize_version: int = 2
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType(
        {
            COMPOUNDS: _COMPOUNDS_DECLARATION,
            ANNOTATIONS: _ANNOTATIONS_DECLARATION,
            ANNOTATION_COMPOUND_LINKS: _ANNOTATION_LINKS_DECLARATION,
            BIOACTIVITIES: _BIOACTIVITIES_DECLARATION,
            BIOACTIVITY_COMPOUND_LINKS: _BIOACTIVITY_COMPOUND_LINKS_DECLARATION,
            BIOACTIVITY_SUMMARIES: _BIOACTIVITY_SUMMARIES_DECLARATION,
            BIOACTIVITY_TARGET_LINKS: _BIOACTIVITY_TARGET_LINKS_DECLARATION,
        }
    )
    selection: SelectionRule | None = None
    ceilings: Ceilings = Ceilings(
        max_requests={HOST: MAX_REQUESTS, FTP_HOST: MAX_FTP_REQUESTS},
        max_bytes=MAX_BYTES,
    )

    def __init__(self) -> None:
        """Initialize per-run planning and normalization state."""
        self._source_table: tuple[SourceRow, ...] | None = None
        self._dsns: dict[str, str] = {}
        self._registry: Registry | None = None
        self._license_cache: dict[str | None, str] = {}
        self._plan_targets: dict[tuple[str, bytes | None], _PlanTarget] = {}
        self._prefetched: dict[tuple[str, bytes | None], Retrieved] = {}
        self._compound_dates: dict[str, dt.date | None] = {}
        self._assay_summaries: dict[str, AssaySummary] = {}
        self._options: _ParsedOptions | None = None
        self._known_headings: frozenset[tuple[str, str]] = frozenset()
        self._whole_readers: dict[tuple[str, str], list[HeadingEntry]] = {}
        self._named_readers: dict[tuple[str, str], list[HeadingEntry]] = {}
        self._named_reads: frozenset[tuple[str, str]] = frozenset()
        self._selected_named: frozenset[str] = frozenset()
        self._seen_annotations: dict[tuple[str, str, int], Annotation] = {}
        self._emitted_annotations: set[tuple[str, str, int]] = set()
        self._seen_annotation_links: set[tuple[str, str, int, str]] = set()
        self._seen_heading_totals: dict[tuple[str, str], int] = {}

    async def load_listed(self, context: AdapterContext) -> Listed:
        """Fetch PubChem's source table before recipe normalization.

        Called by the engine when a `pubchem` recipe states source filters so
        that display names resolve to immutable DSNs. The parsed table is
        cached on this adapter instance so `plan` reuses it without sending a
        second request.

        Args:
            context: The adapter's context.

        Returns:
            `Listed(pubchem_sources=...)`.
        """
        table = await self._ensure_source_table(context)
        return Listed(pubchem_sources=table)

    async def _ensure_source_table(
        self, context: AdapterContext
    ) -> tuple[SourceRow, ...]:
        if self._source_table is None:
            retrieved = await context.read_api(SOURCE_TABLE_URL)
            if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
                msg = "PubChem source table returned no body"
                raise InternalError(msg)
            self._source_table = parse_source_table(retrieved.body)
            self._dsns = dsns_of_names(self._source_table)
        return self._source_table

    def _annotation_license(self, source_dsn: str | None) -> str:
        cached = self._license_cache.get(source_dsn)
        if cached is not None:
            return cached
        if self._registry is None:
            self._registry = _load_shipped_registry()
        assigned = assign_license(
            self._registry, ANNOTATIONS, [{"source_dsn": source_dsn}]
        ).license
        self._license_cache[source_dsn] = assigned
        return assigned

    def _to_core_annotation(self, raw: RawAnnotation) -> tuple[Annotation, str | None]:
        dsn = annotation_dsn(raw.source_name, self._dsns)
        license_id = self._annotation_license(dsn)
        model = served(
            Annotation,
            {
                "anid": raw.anid,
                "heading": raw.heading,
                "heading_type": raw.heading_type,
                "source_name": raw.source_name,
                "license": license_id,
                "cids": list(raw.cids),
                "hashed": {
                    "source_id": raw.source_id,
                    "name": raw.name,
                    "url": raw.url,
                    "value_text": raw.value_text,
                    "external_table_name": raw.external_table_name,
                    "is_pointer": raw.is_pointer,
                    "repaired": raw.repaired,
                },
                "license_keys": [{"source_dsn": dsn}],
            },
            "annotation",
        )
        return model, dsn

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Return a rolling resolution because PubChem has no releases.

        Args:
            context: The adapter's context.
            source: The normalized `pubchem` source.

        Returns:
            `Resolution(releases=None, upstream_state=None)`.
        """
        _ = (context, source)
        return Resolution(releases=None, upstream_state=None)

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Discover PubChem pages, compounds, and assay versions, and build the plan.

        Args:
            context: The adapter's context.
            source: The normalized `pubchem` source.
            pin: The resolved rolling pin.

        Returns:
            The checked `Plan` carrying `parts: PubchemAccounting`.
        """
        _ = pin
        self._reset_run_state()
        options = _parse_options(source)
        self._options = options
        source_table = await self._ensure_source_table(context)
        builder = _PlanBuilder(self._plan_targets)

        (
            listed_headings,
            page1_cache,
            whole_planned,
            linked_cids,
        ) = await self._plan_whole_headings(context, options, source_table, builder)

        compound_statuses, outcomes = await self._plan_compound_probes(
            context, source, linked_cids
        )
        assay_answers = await self._plan_assay_probes(context, options)

        accounting = account_pubchem(
            PubchemRequest(
                ids=source.ids,
                linked=linked_cids,
                assays=options.assay_ids,
                sources=options.assay_filter,
            ),
            compound_statuses,
            outcomes,
            assay_answers,
        )

        selected_named = () if accounting.select is None else accounting.select.selected
        self._selected_named = frozenset(selected_named)

        await self._plan_named_annotations(
            context,
            options=options,
            selected_named=selected_named,
            listed_headings=listed_headings,
            page1_cache=page1_cache,
            whole_planned=whole_planned,
            builder=builder,
        )

        selected_linked = (
            () if accounting.headings is None else accounting.headings.selected
        )
        _plan_compound_batches(
            source.record_sets,
            tuple(sorted(set(selected_named) | set(selected_linked))),
            builder,
        )

        if accounting.assays is not None:
            await self._plan_assays(
                context, source.record_sets, accounting.assays.entries, builder
            )

        missing = (
            {}
            if accounting.select is None
            else {entry.id: entry.reason for entry in accounting.select.missing}
        )
        excluded = None if accounting.select is None else accounting.select.excluded
        return Plan(
            requests=tuple(builder.requests),
            missing=missing,
            excluded=excluded,
            parts=accounting,
        )

    async def _plan_whole_headings(
        self,
        context: AdapterContext,
        options: _ParsedOptions,
        source_table: tuple[SourceRow, ...],
        builder: "_PlanBuilder",
    ) -> tuple[
        tuple[Heading, ...],
        dict[tuple[str, str], HeadingPage | None],
        set[tuple[str, str]],
        tuple[str, ...] | None,
    ]:
        needs_annotations = options.whole_headings is not None or (
            options.compounds_part is not None
            and options.compounds_part.selects_annotations()
        )
        page1_cache: dict[tuple[str, str], HeadingPage | None] = {}
        whole_planned: set[tuple[str, str]] = set()
        if not needs_annotations:
            return (), page1_cache, whole_planned, None

        retrieved = await context.read_api(HEADINGS_LIST_URL)
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "PubChem headings list returned no body"
            raise InternalError(msg)
        listed_headings = parse_headings_list(retrieved.body)
        read_h = headings_read(
            options.whole_headings,
            options.compounds_part,
            listed_headings,
            run="recipe",
        )
        self._init_annotation_readers(options, listed_headings)
        if options.whole_headings is None or read_h.headings is None:
            return listed_headings, page1_cache, whole_planned, None

        upstream = Upstream(headings=listed_headings, sources=source_table)
        whole_raw = await self._collect_whole_heading_pages(
            context,
            read_h.headings,
            linked_compounds=options.whole_headings.linked_compounds,
            page1_cache=page1_cache,
            whole_planned=whole_planned,
            builder=builder,
        )
        if not options.whole_headings.linked_compounds:
            return listed_headings, page1_cache, whole_planned, None

        try:
            selected_ann = select_annotations(
                options.whole_headings, None, None, whole_raw, upstream
            )
        except DuplicateRecordIdError as err:
            err.attach_origin(Origin.UPSTREAM)
            raise
        return (
            listed_headings,
            page1_cache,
            whole_planned,
            selected_ann.linked_compounds,
        )

    async def _collect_whole_heading_pages(  # noqa: PLR0913 - internal helper
        self,
        context: AdapterContext,
        headings: Sequence[Heading],
        *,
        linked_compounds: bool,
        page1_cache: dict[tuple[str, str], HeadingPage | None],
        whole_planned: set[tuple[str, str]],
        builder: "_PlanBuilder",
    ) -> list[Annotation]:
        collected: list[Annotation] = []
        for heading_obj in headings:
            h_key = (heading_obj.heading, heading_obj.heading_type)
            page1 = await self._read_heading_page_opt(
                context, heading_obj.heading, heading_obj.heading_type, 1
            )
            page1_cache[h_key] = page1
            if page1 is None:
                continue
            whole_planned.add(h_key)
            _plan_heading_pages(heading_obj, page1.total_pages, builder)
            if linked_compounds:
                collected.extend(
                    await self._read_remaining_heading_annotations(
                        context, heading_obj, page1
                    )
                )
        return collected

    async def _read_remaining_heading_annotations(
        self, context: AdapterContext, heading_obj: Heading, page1: HeadingPage
    ) -> list[Annotation]:
        out = [self._to_core_annotation(raw)[0] for raw in page1.annotations]
        for page_num in range(2, page1.total_pages + 1):
            extra = await self._read_heading_page_opt(
                context, heading_obj.heading, heading_obj.heading_type, page_num
            )
            if extra is None:
                msg = (
                    f"PubChem heading {heading_obj.heading!r} vanished"
                    f" at page {page_num}"
                )
                raise UpstreamError(msg)
            if extra.total_pages != page1.total_pages:
                msg = (
                    f"PubChem heading {heading_obj.heading!r} changed TotalPages"
                    f" from {page1.total_pages} to {extra.total_pages}"
                )
                raise UpstreamError(msg)
            out.extend(self._to_core_annotation(raw)[0] for raw in extra.annotations)
        return out

    async def _plan_compound_probes(
        self,
        context: AdapterContext,
        source: NormalizedSource,
        linked_cids: tuple[str, ...] | None,
    ) -> tuple[dict[str, str], dict[str, Outcome] | None]:
        all_cids = tuple(sorted(set(source.ids or ()) | set(linked_cids or ())))
        if not all_cids:
            return {}, None
        statuses, self._compound_dates = await _probe_compounds(context, all_cids)
        if source.window is None or source.ids is None:
            return statuses, None
        window = parse_window(source.window.since, source.window.before)
        outcomes: dict[str, Outcome] = {}
        for cid in source.ids:
            if statuses.get(cid) != "returned":
                continue
            creation = self._compound_dates.get(cid)
            interval = (
                public_interval(None, Precision.UNKNOWN)
                if creation is None
                else public_interval(
                    parse_date_string(creation.isoformat()), Precision.DAY
                )
            )
            outcomes[cid] = window_outcome(interval, window)
        return statuses, outcomes

    async def _plan_assay_probes(
        self, context: AdapterContext, options: _ParsedOptions
    ) -> dict[str, AssayAnswer]:
        if options.assay_ids is None:
            return {}
        self._assay_summaries = await _fetch_assay_summaries(context, options.assay_ids)
        answers: dict[str, AssayAnswer] = {}
        for aid in options.assay_ids:
            summary = self._assay_summaries.get(aid)
            if summary is None:
                answers[aid] = AssayAnswer(status="not_found")
                continue
            dsn = annotation_dsn(summary.source_name, self._dsns)
            answers[aid] = served(
                AssayAnswer,
                {
                    "status": "returned",
                    "dsn": dsn,
                    "version": summary.version,
                    "revision": summary.revision,
                },
                "assay summary",
            )
        return answers

    async def _plan_named_annotations(  # noqa: PLR0913 - internal helper
        self,
        context: AdapterContext,
        *,
        options: _ParsedOptions,
        selected_named: Sequence[str],
        listed_headings: tuple[Heading, ...],
        page1_cache: dict[tuple[str, str], HeadingPage | None],
        whole_planned: set[tuple[str, str]],
        builder: "_PlanBuilder",
    ) -> None:
        if (
            options.compounds_part is None
            or not options.compounds_part.selects_annotations()
            or not selected_named
        ):
            return
        if options.compounds_part.all_headings:
            _plan_compound_pugviews(selected_named, builder)
            return
        read_c = headings_read(
            None, options.compounds_part, listed_headings, run="recipe"
        )
        named_headings = read_c.compounds or ()
        extra_pages = await self._count_extra_heading_pages(
            context, named_headings, page1_cache, whole_planned
        )
        if extra_pages <= len(selected_named):
            for heading_obj in named_headings:
                page1 = page1_cache.get((heading_obj.heading, heading_obj.heading_type))
                if page1 is not None:
                    _plan_heading_pages(heading_obj, page1.total_pages, builder)
        else:
            _plan_compound_pugviews(selected_named, builder)

    async def _plan_assays(
        self,
        context: AdapterContext,
        record_sets: Sequence[str],
        entries: Sequence[AssayEntry],
        builder: "_PlanBuilder",
    ) -> None:
        want_csv = bool(
            set(record_sets) & {"bioactivities", "bioactivity_compound_links"}
        )
        want_targets = "bioactivity_target_links" in record_sets
        want_summaries = "bioactivity_summaries" in record_sets
        if want_summaries and entries:
            builder.add(
                PlannedRequest(
                    url=BIOACTIVITIES_TSV_URL,
                    response_class=ResponseClass.FILE,
                    normalized=True,
                ),
                _BioactivitySummariesTarget(
                    aids=tuple(sorted(entry.aid for entry in entries))
                ),
            )
        for entry in entries:
            aid = entry.aid
            version = entry.version
            revision = entry.revision
            summary = self._assay_summaries[aid]
            if want_csv:
                await _plan_assay_csv(
                    context,
                    aid=aid,
                    version=version,
                    revision=revision,
                    sid_count=summary.sid_count,
                    want_targets=want_targets,
                    builder=builder,
                )
            elif want_targets:
                builder.add(
                    PlannedRequest(
                        url=assay_summary_url((aid,)),
                        response_class=ResponseClass.API,
                        normalized=True,
                    ),
                    _AssaySummaryOnlyTarget(
                        aid=aid, version=version, revision=revision
                    ),
                )

    def _reset_run_state(self) -> None:
        self._plan_targets = {}
        self._prefetched = {}
        self._compound_dates = {}
        self._assay_summaries = {}
        self._options = None
        self._known_headings = frozenset()
        self._whole_readers = {}
        self._named_readers = {}
        self._named_reads = frozenset()
        self._selected_named = frozenset()
        self._seen_annotations = {}
        self._emitted_annotations = set()
        self._seen_annotation_links = set()
        self._seen_heading_totals = {}

    def _init_annotation_readers(
        self, options: _ParsedOptions, listed_headings: tuple[Heading, ...]
    ) -> None:
        known = frozenset((h.heading, h.heading_type) for h in listed_headings)
        self._known_headings = known
        whole_readers: dict[tuple[str, str], list[HeadingEntry]] = {}
        if options.whole_headings is not None:
            for entry in options.whole_headings.entries:
                for key in entry_headings(entry, known):
                    whole_readers.setdefault(key, []).append(entry)
        named_readers: dict[tuple[str, str], list[HeadingEntry]] = {}
        if options.compounds_part is not None:
            for entry in options.compounds_part.headings:
                for key in entry_headings(entry, known):
                    named_readers.setdefault(key, []).append(entry)
        self._whole_readers = whole_readers
        self._named_readers = named_readers
        if options.compounds_part is not None and options.compounds_part.all_headings:
            self._named_reads = frozenset(
                key for key in known if key[1] in HEADING_TYPES
            )
        else:
            self._named_reads = frozenset(named_readers.keys())

    async def _read_heading_page_opt(
        self,
        context: AdapterContext,
        heading: str,
        heading_type: str,
        page: int,
    ) -> HeadingPage | None:
        req = PlannedRequest(
            url=heading_page_url(heading, heading_type, page),
            response_class=ResponseClass.API,
            normalized=True,
        )
        try:
            retrieved = await context.read_api(req)
        except UpstreamError as err:
            if err.status == _NOT_FOUND:
                return None
            raise
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "PubChem heading page returned no body"
            raise InternalError(msg)
        self._prefetched[(req.url, req.body)] = retrieved
        return parse_heading_page(
            retrieved.body, heading=heading, heading_type=heading_type
        )

    async def _count_extra_heading_pages(
        self,
        context: AdapterContext,
        headings: Sequence[Heading],
        page1_cache: dict[tuple[str, str], HeadingPage | None],
        whole_planned: set[tuple[str, str]],
    ) -> int:
        extra = 0
        for heading_obj in headings:
            h_key = (heading_obj.heading, heading_obj.heading_type)
            if h_key not in page1_cache:
                page1_cache[h_key] = await self._read_heading_page_opt(
                    context, heading_obj.heading, heading_obj.heading_type, 1
                )
            page1 = page1_cache[h_key]
            if page1 is not None and h_key not in whole_planned:
                extra += page1.total_pages
        return extra

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Reuse prefetched heading pages and send remaining requests (ADR 0102)."""
        retrieved: list[Retrieved] = []
        for request in plan.requests:
            cached = self._prefetched.get((request.url, request.body))
            if cached is not None and cached.request == request:
                retrieved.append(cached)
            elif request.response_class is ResponseClass.API:
                retrieved.append(await context.read_api(request))
            else:
                retrieved.append(await context.download(request))
        return tuple(retrieved)

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Normalize one fetched PubChem response into declared Arrow batches.

        Args:
            context: The adapter's context.
            source: The normalized `pubchem` source.
            retrieved: One fetched PUG-REST or PUG-View artifact.

        Yields:
            `(record_set_name, RecordBatch)` pairs matching ADR 0096 schemas.
        """
        target = self._resolve_target_only(retrieved)
        wanted = frozenset(source.record_sets)
        if isinstance(target, _BioactivitySummariesTarget):
            chunks = [chunk async for chunk in context.read_blob(retrieved.raw_sha256)]
            rows = parse_bioactivities_tsv(chunks, wanted_aids=frozenset(target.aids))
            if "bioactivity_summaries" in wanted and rows:
                yield (
                    BIOACTIVITY_SUMMARIES,
                    _bioactivity_summaries_batch(
                        rows, self._assay_summaries, self._dsns
                    ),
                )
            return
        if retrieved.body is None:
            msg = "PubChem API response carries no body"
            raise InternalError(msg)
        for pair in self._normalize_target(target, retrieved.body, wanted):
            yield pair

    def _resolve_target_only(self, retrieved: Retrieved) -> _PlanTarget:
        request = retrieved.request
        if request is None:
            msg = "PubChem normalize received an artifact with no planned request"
            raise InternalError(msg)
        target = self._plan_targets.get((request.url, request.body))
        if target is None:
            msg = "PubChem normalize received an unplanned artifact"
            raise InternalError(msg)
        return target

    def _normalize_target(
        self, target: _PlanTarget, body: bytes, wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        if isinstance(target, _CompoundBatchTarget):
            return self._normalize_compound_batch(target, body, wanted)
        if isinstance(target, _HeadingPageTarget):
            return self._normalize_heading_page(target, body, wanted)
        if isinstance(target, _CompoundPugViewTarget):
            raw_anns = parse_compound_pugview(body, cid=target.cid)
            return self._normalize_annotations(raw_anns, wanted)
        if isinstance(target, _AssayCsvTarget):
            return self._normalize_assay_csv(target, body, wanted)
        if isinstance(target, _AssaySummaryOnlyTarget):
            return self._normalize_assay_summary_only(target, wanted)
        return []

    def _normalize_compound_batch(
        self, target: _CompoundBatchTarget, body: bytes, wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        rows_map = parse_compounds_csv(body)
        selected = [rows_map[cid] for cid in target.cids if cid in rows_map]
        if "compounds" in wanted and selected:
            return [(COMPOUNDS, _compounds_batch(selected, self._compound_dates))]
        return []

    def _normalize_heading_page(
        self, target: _HeadingPageTarget, body: bytes, wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        page = parse_heading_page(
            body, heading=target.heading, heading_type=target.heading_type
        )
        h_key = (target.heading, target.heading_type)
        prev_total = self._seen_heading_totals.setdefault(h_key, page.total_pages)
        if (
            page.total_pages != target.expected_total_pages
            or page.total_pages != prev_total
        ):
            msg = (
                f"PubChem heading {target.heading!r} TotalPages drifted"
                f" ({page.total_pages} != {target.expected_total_pages})"
            )
            raise UpstreamError(msg)
        return self._normalize_annotations(page.annotations, wanted)

    def _normalize_assay_csv(
        self, target: _AssayCsvTarget, body: bytes, wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        summary = self._assay_summaries[target.aid]
        dsn = annotation_dsn(summary.source_name, self._dsns)
        bio_rows, comp_links = parse_assay_csv(
            body, aid=target.aid, version=target.version, revision=target.revision
        )
        out: list[tuple[str, pa.RecordBatch]] = []
        if "bioactivities" in wanted and bio_rows:
            out.append((BIOACTIVITIES, _bioactivities_batch(bio_rows, summary, dsn)))
        if "bioactivity_compound_links" in wanted and comp_links:
            out.append(
                (
                    BIOACTIVITY_COMPOUND_LINKS,
                    _bioactivity_compound_links_batch(comp_links, summary, dsn),
                )
            )
        if (
            target.emit_targets
            and "bioactivity_target_links" in wanted
            and summary.targets
        ):
            out.append(
                (
                    BIOACTIVITY_TARGET_LINKS,
                    _bioactivity_target_links_batch(
                        target.aid, target.version, target.revision, summary, dsn
                    ),
                )
            )
        return out

    def _normalize_assay_summary_only(
        self, target: _AssaySummaryOnlyTarget, wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        summary = self._assay_summaries[target.aid]
        dsn = annotation_dsn(summary.source_name, self._dsns)
        if "bioactivity_target_links" in wanted and summary.targets:
            return [
                (
                    BIOACTIVITY_TARGET_LINKS,
                    _bioactivity_target_links_batch(
                        target.aid, target.version, target.revision, summary, dsn
                    ),
                )
            ]
        return []

    def _normalize_annotations(
        self, raw_anns: Sequence[RawAnnotation], wanted: frozenset[str]
    ) -> list[tuple[str, pa.RecordBatch]]:
        ann_rows: list[tuple[RawAnnotation, str | None]] = []
        link_rows: list[tuple[RawAnnotation, str, str | None]] = []

        for raw in raw_anns:
            chosen = self._evaluate_annotation(raw)
            if chosen is None:
                continue
            a_key, dsn, selected_cids = chosen
            if a_key not in self._emitted_annotations:
                self._emitted_annotations.add(a_key)
                ann_rows.append((raw, dsn))
            for cid in sorted(selected_cids):
                l_key = (*a_key, cid)
                if l_key not in self._seen_annotation_links:
                    self._seen_annotation_links.add(l_key)
                    link_rows.append((raw, cid, dsn))

        out: list[tuple[str, pa.RecordBatch]] = []
        if "annotations" in wanted and ann_rows:
            out.append((ANNOTATIONS, _annotations_batch(ann_rows)))
        if "annotation_compound_links" in wanted and link_rows:
            out.append((ANNOTATION_COMPOUND_LINKS, _annotation_links_batch(link_rows)))
        return out

    def _evaluate_annotation(
        self, raw: RawAnnotation
    ) -> tuple[tuple[str, str, int], str | None, set[str]] | None:
        options = self._options
        if options is None:  # pragma: no cover - plan initializes options
            msg = "PubChem normalize called before plan"
            raise InternalError(msg)
        h_key = (raw.heading, raw.heading_type)
        in_whole = h_key in self._whole_readers
        in_named = h_key in self._named_reads and bool(
            self._selected_named.intersection(raw.cids)
        )
        if not (in_whole or in_named):
            return None
        ann, dsn = self._to_core_annotation(raw)
        a_key = (ann.heading, ann.heading_type, ann.anid)
        first = self._seen_annotations.setdefault(a_key, ann)
        if not first.agrees_with(ann):
            err = DuplicateRecordIdError(
                f"two copies of PubChem annotation {ann.anid} under"
                f" {ann.heading!r} disagree"
            )
            err.attach_origin(Origin.UPSTREAM)
            raise err
        selected_cids = self._selected_annotation_cids(
            h_key, ann, dsn, in_whole=in_whole, in_named=in_named, options=options
        )
        if selected_cids is None:
            return None
        return a_key, dsn, selected_cids

    def _selected_annotation_cids(  # noqa: PLR0913 - internal filter helper
        self,
        h_key: tuple[str, str],
        ann: Annotation,
        dsn: str | None,
        *,
        in_whole: bool,
        in_named: bool,
        options: _ParsedOptions,
    ) -> set[str] | None:
        selected_cids: set[str] = set()
        chosen = False
        if in_whole and any(
            _entry_passes(entry, ann, dsn) for entry in self._whole_readers[h_key]
        ):
            chosen = True
            selected_cids.update(ann.cids)
        if in_named and options.compounds_part is not None:
            named_passes = options.compounds_part.all_headings or any(
                _entry_passes(entry, ann, dsn) for entry in self._named_readers[h_key]
            )
            if named_passes:
                chosen = True
                selected_cids.update(self._selected_named.intersection(ann.cids))
        return selected_cids if chosen else None


class _PlanBuilder:
    def __init__(self, targets: dict[tuple[str, bytes | None], _PlanTarget]) -> None:
        self.requests: list[PlannedRequest] = []
        self._keys: set[tuple[str, bytes | None]] = set()
        self._targets = targets

    def add(self, req: PlannedRequest, target: _PlanTarget) -> None:
        key = (req.url, req.body)
        if key in self._keys:
            return
        self._keys.add(key)
        self.requests.append(req)
        self._targets[key] = target


def _plan_heading_pages(
    heading_obj: Heading, total_pages: int, builder: _PlanBuilder
) -> None:
    for page_num in range(1, total_pages + 1):
        builder.add(
            PlannedRequest(
                url=heading_page_url(
                    heading_obj.heading, heading_obj.heading_type, page_num
                ),
                response_class=ResponseClass.API,
                normalized=True,
            ),
            _HeadingPageTarget(
                heading=heading_obj.heading,
                heading_type=heading_obj.heading_type,
                page=page_num,
                expected_total_pages=total_pages,
            ),
        )


def _plan_compound_pugviews(cids: Sequence[str], builder: _PlanBuilder) -> None:
    for cid in cids:
        builder.add(
            PlannedRequest(
                url=compound_pugview_url(cid),
                response_class=ResponseClass.API,
                normalized=True,
            ),
            _CompoundPugViewTarget(cid=cid),
        )


def _plan_compound_batches(
    record_sets: Sequence[str], cids: tuple[str, ...], builder: _PlanBuilder
) -> None:
    if "compounds" not in record_sets or not cids:
        return
    for start in range(0, len(cids), COMPOUND_BATCH_SIZE):
        batch = cids[start : start + COMPOUND_BATCH_SIZE]
        builder.add(
            PlannedRequest(
                url=COMPOUND_PROPERTY_URL,
                response_class=ResponseClass.API,
                normalized=True,
                body=compound_batch_body(batch),
                content_type=FORM_CONTENT_TYPE,
            ),
            _CompoundBatchTarget(cids=batch),
        )


async def _plan_assay_csv(  # noqa: PLR0913 - internal planner helper
    context: AdapterContext,
    *,
    aid: str,
    version: int,
    revision: int,
    sid_count: int,
    want_targets: bool,
    builder: _PlanBuilder,
) -> None:
    if sid_count <= ASSAY_LISTKEY_PAGE_SIZE:
        builder.add(
            PlannedRequest(
                url=assay_csv_url(aid, version, revision),
                response_class=ResponseClass.API,
                normalized=True,
            ),
            _AssayCsvTarget(
                aid=aid, version=version, revision=revision, emit_targets=want_targets
            ),
        )
        return
    lk_res = await context.read_api(assay_listkey_url(aid))
    if lk_res.body is None:  # pragma: no cover - `read_api` returns bytes
        msg = "PubChem listkey response returned no body"
        raise InternalError(msg)
    listkey = parse_listkey(lk_res.body)
    for offset in range(0, sid_count, ASSAY_LISTKEY_PAGE_SIZE):
        paging = ListKeySlice(
            listkey=listkey, start=offset, count=ASSAY_LISTKEY_PAGE_SIZE
        )
        builder.add(
            PlannedRequest(
                url=assay_csv_url(aid, version, revision, paging=paging),
                response_class=ResponseClass.API,
                normalized=True,
            ),
            _AssayCsvTarget(
                aid=aid,
                version=version,
                revision=revision,
                emit_targets=(offset == 0 and want_targets),
            ),
        )


def _entry_passes(entry: HeadingEntry, ann: Annotation, dsn: str | None) -> bool:
    return entry.sources.passes(dsn) and (
        entry.labels is None or ann.license in entry.labels
    )


async def _probe_compounds(
    context: AdapterContext, cids: tuple[str, ...]
) -> tuple[dict[str, str], dict[str, dt.date | None]]:
    statuses: dict[str, str] = {}
    dates: dict[str, dt.date | None] = {}
    undated = await _probe_compound_dates(context, cids, statuses, dates)
    if undated:
        await _probe_undated_compounds(context, undated, statuses, dates)
    return statuses, dates


async def _probe_compound_dates(
    context: AdapterContext,
    cids: tuple[str, ...],
    statuses: dict[str, str],
    dates: dict[str, dt.date | None],
) -> list[str]:
    undated: list[str] = []
    for start in range(0, len(cids), COMPOUND_BATCH_SIZE):
        batch = cids[start : start + COMPOUND_BATCH_SIZE]
        parsed = await _read_dates_batch(context, batch)
        if parsed is None:
            for cid in batch:
                statuses[cid] = "not_found"
            continue
        for cid in batch:
            if cid not in parsed:
                statuses[cid] = "not_found"
            elif parsed[cid] is not None:
                statuses[cid] = "returned"
                dates[cid] = parsed[cid]
            else:
                undated.append(cid)
    return undated


async def _read_dates_batch(
    context: AdapterContext, batch: tuple[str, ...]
) -> dict[str, dt.date | None] | None:
    try:
        retrieved = await context.read_api(
            COMPOUND_DATES_URL,
            body=compound_batch_body(batch),
            content_type=FORM_CONTENT_TYPE,
        )
    except UpstreamError as err:
        if err.status == _NOT_FOUND:
            return None
        raise
    if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
        msg = "PubChem compound dates returned no body"
        raise InternalError(msg)
    return parse_compound_dates(retrieved.body)


async def _probe_undated_compounds(
    context: AdapterContext,
    cids: Sequence[str],
    statuses: dict[str, str],
    dates: dict[str, dt.date | None],
) -> None:
    for start in range(0, len(cids), COMPOUND_BATCH_SIZE):
        batch = tuple(cids[start : start + COMPOUND_BATCH_SIZE])
        present = await _read_csv_probe_batch(context, batch)
        for cid in batch:
            if present is not None and cid in present:
                statuses[cid] = "returned"
                dates[cid] = None
            else:
                statuses[cid] = "not_found"


async def _read_csv_probe_batch(
    context: AdapterContext, batch: tuple[str, ...]
) -> dict[str, CompoundRow] | None:
    try:
        retrieved = await context.read_api(
            COMPOUND_PROPERTY_URL,
            body=compound_batch_body(batch),
            content_type=FORM_CONTENT_TYPE,
        )
    except UpstreamError as err:
        if err.status == _NOT_FOUND:
            return None
        raise
    if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
        msg = "PubChem compound CSV probe returned no body"
        raise InternalError(msg)
    return parse_compounds_csv(retrieved.body)


async def _fetch_assay_summaries(
    context: AdapterContext, aids: tuple[str, ...]
) -> dict[str, AssaySummary]:
    summaries: dict[str, AssaySummary] = {}
    for start in range(0, len(aids), ASSAY_BATCH_SIZE):
        batch = aids[start : start + ASSAY_BATCH_SIZE]
        try:
            retrieved = await context.read_api(assay_summary_url(batch))
        except UpstreamError as err:
            if err.status == _NOT_FOUND:
                continue
            raise
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "PubChem assay summaries returned no body"
            raise InternalError(msg)
        summaries.update(parse_assay_summaries(retrieved.body))
    return summaries


def _compounds_batch(
    rows: Sequence[CompoundRow], dates: Mapping[str, dt.date | None]
) -> pa.RecordBatch:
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


def _annotations_batch(
    rows: Sequence[tuple[RawAnnotation, str | None]],
) -> pa.RecordBatch:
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


def _annotation_links_batch(
    rows: Sequence[tuple[RawAnnotation, str, str | None]],
) -> pa.RecordBatch:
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


def _bioactivities_batch(
    rows: Sequence[BioactivityRow], summary: AssaySummary, dsn: str | None
) -> pa.RecordBatch:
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
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITIES_SCHEMA)


def _bioactivity_compound_links_batch(
    rows: Sequence[BioactivityCompoundLink], summary: AssaySummary, dsn: str | None
) -> pa.RecordBatch:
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


def _bioactivity_target_links_batch(
    aid: str,
    version: int,
    revision: int,
    summary: AssaySummary,
    dsn: str | None,
) -> pa.RecordBatch:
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


def _bioactivity_summaries_batch(
    rows: Sequence[BioactivitySummaryRow],
    summaries: Mapping[str, AssaySummary],
    dsns: Mapping[str, str],
) -> pa.RecordBatch:
    public_on: list[dt.date | None] = []
    public_precision: list[str] = []
    source_names: list[str] = []
    source_dsns: list[str | None] = []
    for row in rows:
        summary = summaries.get(row.aid)
        pub_date = None if summary is None else summary.last_data_change
        public_on.append(pub_date)
        public_precision.append("day" if pub_date is not None else "unknown")
        src_name = "" if summary is None else summary.source_name
        source_names.append(src_name)
        source_dsns.append(annotation_dsn(src_name, dsns) if src_name else None)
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
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITY_SUMMARIES_SCHEMA)
