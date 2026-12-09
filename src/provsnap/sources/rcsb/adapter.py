# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in RCSB PDB adapter (`RcsbAdapter`, ADR 0093)."""

import datetime as dt
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, override

import pyarrow as pa

from provsnap._core.dates import (
    Excluded,
    Outcome,
    Precision,
    count_excluded,
    parse_window,
    public_interval,
    window_outcome,
)
from provsnap._core.errors import (
    InternalError,
    PlanOverCeilingError,
    UpstreamError,
)
from provsnap._core.sequences import canonical_sequence, sequence_sha256
from provsnap._core.values import date_of, parse_date_string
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
from provsnap.sources.rcsb.responses import (
    PlannedEntry,
    RcsbEntry,
    read_graphql_entries,
    read_holdings_status,
    read_planned_entries,
    read_search_page,
)

__all__ = [
    "BATCH_SIZE",
    "BCIF_HOST",
    "DATA_HOST",
    "ENTRIES",
    "ENTRIES_SCHEMA",
    "FILES",
    "FILES_SCHEMA",
    "GRAPHQL_URL",
    "HOLDINGS_PROBE_URL",
    "LIGANDS",
    "LIGANDS_SCHEMA",
    "MAX_BYTES",
    "MAX_REQUESTS",
    "POLYMER_ENTITIES",
    "POLYMER_ENTITIES_SCHEMA",
    "SEARCH_HOST",
    "SEARCH_PAGE_SIZE",
    "SEARCH_URL",
    "VERSIONED_HOST",
    "RcsbAdapter",
    "bcif_url",
    "graphql_body",
    "holdings_status_url",
    "plan_graphql_body",
    "search_query_body",
    "versioned_cif_url",
    "weekly_releases",
]

SEARCH_HOST: Final = "https://search.rcsb.org"
DATA_HOST: Final = "https://data.rcsb.org"
VERSIONED_HOST: Final = "https://files-versioned.wwpdb.org"
BCIF_HOST: Final = "https://models.rcsb.org"

HOSTS: Final = (SEARCH_HOST, DATA_HOST, VERSIONED_HOST, BCIF_HOST)

SEARCH_URL: Final = f"{SEARCH_HOST}/rcsbsearch/v2/query"
GRAPHQL_URL: Final = f"{DATA_HOST}/graphql"
HOLDINGS_PROBE_URL: Final = f"{DATA_HOST}/rest/v1/holdings/status/4HHB"

JSON_CONTENT_TYPE: Final = "application/json"

BATCH_SIZE: Final = 300
"""Maximum entry IDs sent in a single GraphQL batch."""

SEARCH_PAGE_SIZE: Final = 1000
"""Maximum entry IDs requested per Search API page."""

MAX_REQUESTS: Final = 500
"""Default per-host request ceiling for `rcsb`."""

MAX_BYTES: Final = 4 * 1024 * 1024 * 1024
"""Default byte ceiling for `rcsb` file downloads (4 GiB)."""

FIRST_RELEASE_WEDNESDAY: Final = dt.date(1976, 5, 19)
"""First wwPDB Wednesday release date covered by `weekly_releases`."""

ENTRIES: Final = "rcsb.entries"
POLYMER_ENTITIES: Final = "rcsb.polymer_entities"
LIGANDS: Final = "rcsb.ligands"
FILES: Final = "rcsb.files"

_NO_CONTENT: Final = 204
_NOT_FOUND: Final = 404

_PUBLIC_ON = ColumnRole(
    role="date.public",
    basis="initial_release_date",
    bound="exact",
    accession=True,
)
_RESERVED = (
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32(), nullable=True),
    pa.field("_public_precision", pa.string(), nullable=False),
)
_PDB_ID_FIELD = pa.field("pdb_id", pa.string(), nullable=False)
_ENTRY_ID_FIELD = pa.field("entry_id", pa.string(), nullable=False)

ENTRIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        pa.field("legacy_pdb_id", pa.string(), nullable=True),
        pa.field("title", pa.string(), nullable=True),
        pa.field("experimental_methods", pa.list_(pa.string()), nullable=False),
        pa.field("resolution_angstrom", pa.float64(), nullable=True),
        pa.field("deposit_date", pa.date32(), nullable=True),
        pa.field("revision_date", pa.date32(), nullable=True),
        pa.field("major_revision", pa.int64(), nullable=False),
        pa.field("minor_revision", pa.int64(), nullable=False),
    ]
)

POLYMER_ENTITIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("sequence", pa.string(), nullable=False),
        pa.field("sequence_sha256", pa.string(), nullable=False),
        pa.field("length", pa.int64(), nullable=False),
        pa.field("molecule_type", pa.string(), nullable=False),
        pa.field("taxon_ids", pa.list_(pa.int64()), nullable=True),
        pa.field("uniprot_accessions", pa.list_(pa.string()), nullable=False),
        pa.field("chain_ids", pa.list_(pa.string()), nullable=False),
        pa.field("description", pa.string(), nullable=True),
    ]
)

LIGANDS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("comp_id", pa.string(), nullable=False),
        pa.field("name", pa.string(), nullable=True),
        pa.field("formula", pa.string(), nullable=True),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("inchi", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
    ]
)

FILES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _PDB_ID_FIELD,
        _ENTRY_ID_FIELD,
        pa.field("file_kind", pa.string(), nullable=False),
        pa.field("major_revision", pa.int64(), nullable=False),
        pa.field("minor_revision", pa.int64(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("raw_sha256", pa.string(), nullable=False),
        pa.field("raw_size", pa.int64(), nullable=False),
    ]
)

_ENTRIES_DECLARATION = RecordSetDeclaration(
    schema=ENTRIES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _PUBLIC_ON,
        "resolution_angstrom": ColumnRole(
            role="property", unit="angstrom", method="reported"
        ),
        "deposit_date": ColumnRole(
            role="date.deposited", basis="deposit_date", bound="exact"
        ),
        "revision_date": ColumnRole(
            role="date.modified", basis="revision_date", bound="exact"
        ),
    },
    hashed=frozenset(ENTRIES_SCHEMA.names),
    id_prefix="pdb",
    tier="membership",
    inputs="observed",
    selected_by="pdb_id",
)

_POLYMER_ENTITIES_DECLARATION = RecordSetDeclaration(
    schema=POLYMER_ENTITIES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _PUBLIC_ON,
        "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
        "sequence": ColumnRole(role="sequence.polymer"),
        "sequence_sha256": ColumnRole(
            role="sequence.digest",
            digest_of="sequence",
            molecule_type_column="molecule_type",
        ),
        "taxon_ids": ColumnRole(role="taxon"),
    },
    hashed=frozenset(POLYMER_ENTITIES_SCHEMA.names) - {"length"},
    id_prefix="pdb.entity",
    tier="membership",
    inputs="observed",
    selected_by="pdb_id",
)

_LIGANDS_DECLARATION = RecordSetDeclaration(
    schema=LIGANDS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _PUBLIC_ON,
        "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
        "smiles": ColumnRole(role="molecule.smiles"),
        "inchi": ColumnRole(role="molecule.inchi"),
        "inchikey": ColumnRole(role="molecule.inchikey"),
    },
    hashed=frozenset(LIGANDS_SCHEMA.names),
    id_prefix="pdb.ligand",
    tier="membership",
    inputs="observed",
    selected_by="pdb_id",
)

_FILES_DECLARATION = RecordSetDeclaration(
    schema=FILES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _PUBLIC_ON,
        "entry_id": ColumnRole(role="ref", ref_to=ENTRIES),
        "content_sha256": ColumnRole(role="structure.file"),
    },
    hashed=frozenset(FILES_SCHEMA.names) - {"raw_sha256", "raw_size"},
    id_prefix="pdb.file",
    tier="membership",
    inputs="observed",
    selected_by="pdb_id",
)

_PLAN_QUERY: Final = (
    "query($ids: [String!]!) {"
    " entries(entry_ids: $ids) {"
    " rcsb_id"
    " rcsb_accession_info { initial_release_date major_revision minor_revision }"
    " }"
    " }"
)

_FULL_QUERY: Final = (
    "query($ids: [String!]!) {"
    " entries(entry_ids: $ids) {"
    " rcsb_id"
    " struct { title }"
    " exptl { method }"
    " rcsb_entry_info { resolution_combined }"
    " rcsb_accession_info {"
    " initial_release_date deposit_date revision_date"
    " major_revision minor_revision status_code"
    " }"
    " polymer_entities {"
    " rcsb_polymer_entity_container_identifiers {"
    " entity_id auth_asym_ids uniprot_ids"
    " }"
    " rcsb_polymer_entity { pdbx_description }"
    " entity_poly { pdbx_seq_one_letter_code_can rcsb_entity_polymer_type }"
    " rcsb_entity_source_organism { ncbi_taxonomy_id }"
    " }"
    " nonpolymer_entities {"
    " rcsb_nonpolymer_entity_container_identifiers { entity_id }"
    " nonpolymer_comp {"
    " chem_comp { id name formula }"
    " rcsb_chem_comp_descriptor { SMILES SMILES_stereo InChI InChIKey }"
    " }"
    " }"
    " }"
    " }"
)

_POLYMER_TYPE_MAP: Final[Mapping[str, str]] = {
    "Protein": "protein",
    "DNA": "dna",
    "RNA": "rna",
    "NA-hybrid": "na_hybrid",
}


def _update_id_date(update_id: str) -> dt.date:
    year_str, week_str = update_id.split("_")
    return dt.date.fromisocalendar(int(year_str), int(week_str), 3)


def weekly_releases(update_id: str) -> tuple[Release, ...]:
    """Return every weekly wwPDB Wednesday release through `update_id`.

    Args:
        update_id: Weekly release identifier (`YYYY_WW`), such as `"2026_49"`.

    Returns:
        Sorted tuple of weekly `Release` entries up to `update_id`.
    """
    latest = _update_id_date(update_id)
    releases: list[Release] = []
    current = FIRST_RELEASE_WEDNESDAY
    step = dt.timedelta(days=7)
    while current <= latest:
        iso = current.isocalendar()
        releases.append(
            Release(
                release=f"{iso.year}_{iso.week:02d}",
                date=current.isoformat(),
            )
        )
        current += step
    return tuple(releases)


def _legacy_or_extended(pdb_id: str) -> str:
    if pdb_id.startswith("pdb_0000"):
        return pdb_id[8:].upper()
    return pdb_id


def holdings_status_url(pdb_id: str) -> str:
    """Return the holdings status URL for one canonical extended PDB ID.

    Args:
        pdb_id: Canonical extended PDB ID.

    Returns:
        The HTTPS URL on `data.rcsb.org`.
    """
    return f"{DATA_HOST}/rest/v1/holdings/status/{_legacy_or_extended(pdb_id)}"


def versioned_cif_url(pdb_id: str, major: int, minor: int) -> str:
    """Return the immutable wwPDB versioned mmCIF URL for an entry revision.

    Args:
        pdb_id: Canonical extended PDB ID (`pdb_0000xxxx`).
        major: Major revision integer.
        minor: Minor revision integer.

    Returns:
        The HTTPS URL on `files-versioned.wwpdb.org`.
    """
    mid2 = pdb_id[-3:-1]
    return (
        f"{VERSIONED_HOST}/pdb_versioned/data/entries/"
        f"{mid2}/{pdb_id}/{pdb_id}_xyz_v{major}-{minor}.cif.gz"
    )


def bcif_url(pdb_id: str) -> str:
    """Return the ModelServer BinaryCIF URL for one canonical extended PDB ID.

    Args:
        pdb_id: Canonical extended PDB ID.

    Returns:
        The HTTPS URL on `models.rcsb.org`.
    """
    name = pdb_id.removeprefix("pdb_0000")
    return f"{BCIF_HOST}/{name}.bcif.gz"


def plan_graphql_body(pdb_ids: tuple[str, ...]) -> bytes:
    """Serialize one deterministic planning GraphQL request body.

    Args:
        pdb_ids: Canonical extended PDB IDs in byte order.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    payload = {"query": _PLAN_QUERY, "variables": {"ids": list(pdb_ids)}}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def graphql_body(pdb_ids: tuple[str, ...]) -> bytes:
    """Serialize one deterministic full-metadata GraphQL request body.

    Args:
        pdb_ids: Canonical extended PDB IDs in byte order.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    payload = {"query": _FULL_QUERY, "variables": {"ids": list(pdb_ids)}}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def search_query_body(
    *,
    since: str | None,
    before: str | None,
    cutoff: str,
    start: int,
    rows: int = SEARCH_PAGE_SIZE,
) -> bytes:
    """Serialize one deterministic Search API date-window query page.

    Args:
        since: Optional inclusive `YYYY-MM-DD` start date.
        before: Optional exclusive `YYYY-MM-DD` end date.
        cutoff: Inclusive `YYYY-MM-DD` pin cutoff date.
        start: Zero-based pagination offset.
        rows: Page size.

    Returns:
        Compact UTF-8 JSON bytes.
    """
    nodes: list[dict[str, object]] = [
        {
            "type": "terminal",
            "service": "text",
            "parameters": {
                "attribute": "rcsb_accession_info.initial_release_date",
                "operator": "less_or_equal",
                "value": f"{cutoff}T23:59:59Z",
            },
        }
    ]
    if since is not None:
        nodes.append(
            {
                "type": "terminal",
                "service": "text",
                "parameters": {
                    "attribute": "rcsb_accession_info.initial_release_date",
                    "operator": "greater_or_equal",
                    "value": f"{since}T00:00:00Z",
                },
            }
        )
    if before is not None:
        nodes.append(
            {
                "type": "terminal",
                "service": "text",
                "parameters": {
                    "attribute": "rcsb_accession_info.initial_release_date",
                    "operator": "less",
                    "value": f"{before}T00:00:00Z",
                },
            }
        )
    payload = {
        "query": {
            "type": "group",
            "logical_operator": "and",
            "nodes": nodes,
        },
        "return_type": "entry",
        "request_options": {
            "paginate": {"start": start, "rows": rows},
            "results_verbosity": "compact",
            "sort": [
                {
                    "sort_by": "rcsb_entry_container_identifiers.entry_id",
                    "direction": "asc",
                }
            ],
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class _FileTarget:
    pdb_id: str
    file_kind: str
    public_day: int
    major_revision: int
    minor_revision: int


class RcsbAdapter(BaseAdapter):
    """Built-in source adapter for the RCSB Protein Data Bank (ADR 0093)."""

    id: str = "rcsb"
    hosts: tuple[str, ...] = HOSTS
    normalize_version: int = 1
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType(
        {
            ENTRIES: _ENTRIES_DECLARATION,
            POLYMER_ENTITIES: _POLYMER_ENTITIES_DECLARATION,
            LIGANDS: _LIGANDS_DECLARATION,
            FILES: _FILES_DECLARATION,
        }
    )
    selection: SelectionRule | None = None
    ceilings: Ceilings = Ceilings(
        max_requests=dict.fromkeys(HOSTS, MAX_REQUESTS),
        max_bytes=MAX_BYTES,
    )

    def __init__(self) -> None:
        """Initialize per-run file metadata index."""
        self._file_targets: dict[str, _FileTarget] = {}

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read the current wwPDB weekly update ID and build the release listing.

        Args:
            context: The adapter's context.
            source: The normalized `rcsb` source.

        Returns:
            All weekly Wednesday releases through the observed `update_id`.
        """
        _ = source
        retrieved = await context.read_api(HOLDINGS_PROBE_URL)
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "RCSB holdings status returned no body"
            raise InternalError(msg)
        status = read_holdings_status(retrieved.body)
        return Resolution(
            releases=weekly_releases(status.update_id),
            upstream_state=status.update_id,
        )

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Discover or inspect candidate PDB IDs and plan batched fetches.

        Args:
            context: The adapter's context.
            source: The normalized `rcsb` source.
            pin: The resolved weekly pin.

        Returns:
            The planned GraphQL metadata batches, optional coordinate file
            downloads, missing IDs, and window exclusion counts.
        """
        cutoff_day = _cutoff_day(pin)
        cutoff_iso = date_of(cutoff_day).isoformat()
        candidates = await _discover_candidates(context, source, cutoff_iso)
        found_meta = await _fetch_planned_meta(context, candidates)

        window = (
            None
            if source.window is None
            else parse_window(source.window.since, source.window.before)
        )
        missing: dict[str, MissingReason] = {}
        selected: list[PlannedEntry] = []
        outcomes: list[Outcome] = []

        for pdb_id in candidates:
            meta = found_meta.get(pdb_id)
            if meta is None:
                missing[pdb_id] = await _classify_absent(context, pdb_id)
                continue
            if meta.public_day > cutoff_day:
                if source.ids is not None:
                    missing[pdb_id] = "after_pin"
                continue
            if window is not None:
                outcome = window_outcome(
                    public_interval(meta.public_day, Precision.DAY), window
                )
                outcomes.append(outcome)
                if outcome is not Outcome.PASS:
                    if source.ids is not None:
                        missing[pdb_id] = "outside_window"
                    continue
            selected.append(meta)

        excluded: Excluded | None = None
        if window is not None:
            excluded = count_excluded(outcomes)

        requests = self._build_requests(source, selected)
        return Plan(requests=tuple(requests), missing=missing, excluded=excluded)

    def _build_requests(
        self, source: NormalizedSource, selected: list[PlannedEntry]
    ) -> list[PlannedRequest]:
        self._file_targets = {}
        requests: list[PlannedRequest] = []
        want_metadata = bool(
            set(source.record_sets) & {"entries", "polymer_entities", "ligands"}
        )
        selected_ids = tuple(entry.pdb_id for entry in selected)
        if want_metadata and selected_ids:
            for start in range(0, len(selected_ids), BATCH_SIZE):
                batch = selected_ids[start : start + BATCH_SIZE]
                requests.append(
                    PlannedRequest(
                        url=GRAPHQL_URL,
                        response_class=ResponseClass.API,
                        normalized=True,
                        body=graphql_body(batch),
                        content_type=JSON_CONTENT_TYPE,
                    )
                )
        if "files" in source.record_sets:
            file_kinds = _file_kinds(source)
            for entry in selected:
                for kind in file_kinds:
                    req, target = _file_request(entry, kind)
                    requests.append(req)
                    self._file_targets[req.url] = target
        return requests

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Normalize one GraphQL batch or one downloaded coordinate file.

        Args:
            context: The adapter's context.
            source: The normalized `rcsb` source.
            retrieved: One fetched GraphQL batch or downloaded file artifact.

        Yields:
            `(record_set_name, RecordBatch)` pairs matching declared schemas.
        """
        _ = context
        request = retrieved.request
        if request is None:
            msg = "RCSB normalize received an artifact with no planned request"
            raise InternalError(msg)
        if request.response_class is ResponseClass.FILE:
            target = self._file_targets.get(request.url)
            if target is None:
                msg = "RCSB normalize received an unplanned file artifact"
                raise InternalError(msg)
            yield FILES, _file_batch(target, retrieved)
            return
        if retrieved.body is None:
            msg = "RCSB GraphQL response carries no body"
            raise InternalError(msg)
        entries = read_graphql_entries(retrieved.body)
        wanted = frozenset(source.record_sets)
        if "entries" in wanted and entries:
            yield ENTRIES, _entries_batch(entries)
        if "polymer_entities" in wanted:
            batch = _polymer_batch(entries)
            if batch.num_rows > 0:
                yield POLYMER_ENTITIES, batch
        if "ligands" in wanted:
            batch = _ligands_batch(entries)
            if batch.num_rows > 0:
                yield LIGANDS, batch


def _cutoff_day(pin: Pin) -> int:
    if pin.as_of is not None:
        return parse_date_string(pin.as_of)
    if pin.release is not None:
        return parse_date_string(_update_id_date(pin.release).isoformat())
    msg = "an rcsb pin must state either as_of or release"
    raise InternalError(msg)


async def _discover_candidates(
    context: AdapterContext, source: NormalizedSource, cutoff_iso: str
) -> tuple[str, ...]:
    if source.ids is not None:
        return source.ids
    if source.window is None:
        msg = (
            "an rcsb selection without ids or a public date window would crawl"
            " the entire archive"
        )
        raise PlanOverCeilingError(msg)
    discovered: list[str] = []
    start = 0
    while True:
        body = search_query_body(
            since=source.window.since,
            before=source.window.before,
            cutoff=cutoff_iso,
            start=start,
        )
        try:
            retrieved = await context.read_api(
                SEARCH_URL, body=body, content_type=JSON_CONTENT_TYPE
            )
        except UpstreamError as error:
            if error.status == _NO_CONTENT:
                break
            raise
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "RCSB Search API returned no body"
            raise InternalError(msg)
        page = read_search_page(retrieved.body)
        if not page.pdb_ids:
            break
        discovered.extend(page.pdb_ids)
        start += len(page.pdb_ids)
        if start >= page.total_count:
            break
    return tuple(sorted(set(discovered)))


async def _fetch_planned_meta(
    context: AdapterContext, candidates: tuple[str, ...]
) -> dict[str, PlannedEntry]:
    found: dict[str, PlannedEntry] = {}
    for start in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[start : start + BATCH_SIZE]
        retrieved = await context.read_api(
            GRAPHQL_URL,
            body=plan_graphql_body(batch),
            content_type=JSON_CONTENT_TYPE,
        )
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "RCSB GraphQL planning query returned no body"
            raise InternalError(msg)
        for entry in read_planned_entries(retrieved.body):
            found[entry.pdb_id] = entry
    return found


async def _classify_absent(context: AdapterContext, pdb_id: str) -> MissingReason:
    try:
        retrieved = await context.read_api(holdings_status_url(pdb_id))
    except UpstreamError as error:
        if error.status == _NOT_FOUND:
            return "not_found"
        raise
    if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
        msg = "RCSB holdings status returned no body"
        raise InternalError(msg)
    status = read_holdings_status(retrieved.body)
    if status.status == "REMOVED":
        return "removed"
    if status.status == "UNRELEASED":
        return "after_pin"
    return "not_found"


def _file_kinds(source: NormalizedSource) -> tuple[str, ...]:
    raw = source.options.get("files")
    if isinstance(raw, tuple):
        return tuple(str(kind) for kind in raw)
    return ()


def _file_request(entry: PlannedEntry, kind: str) -> tuple[PlannedRequest, _FileTarget]:
    if kind == "mmcif":
        url = versioned_cif_url(
            entry.pdb_id, entry.major_revision, entry.minor_revision
        )
    elif kind == "bcif":
        url = bcif_url(entry.pdb_id)
    else:
        msg = f"unsupported rcsb file kind: {kind!r}"
        raise InternalError(msg)
    req = PlannedRequest(
        url=url,
        response_class=ResponseClass.FILE,
        normalized=True,
        size=None,
    )
    target = _FileTarget(
        pdb_id=entry.pdb_id,
        file_kind=kind,
        public_day=entry.public_day,
        major_revision=entry.major_revision,
        minor_revision=entry.minor_revision,
    )
    return req, target


def _entries_batch(entries: tuple[RcsbEntry, ...]) -> pa.RecordBatch:
    return pa.RecordBatch.from_pydict(
        {
            "_id": [f"pdb:{e.pdb_id}" for e in entries],
            "_public_on": [date_of(e.public_day) for e in entries],
            "_public_precision": [Precision.DAY.value for _ in entries],
            "pdb_id": [e.pdb_id for e in entries],
            "legacy_pdb_id": [
                e.pdb_id[8:].upper() if e.pdb_id.startswith("pdb_0000") else None
                for e in entries
            ],
            "title": [e.title for e in entries],
            "experimental_methods": [list(e.experimental_methods) for e in entries],
            "resolution_angstrom": [e.resolution_angstrom for e in entries],
            "deposit_date": [e.deposit_date for e in entries],
            "revision_date": [e.revision_date for e in entries],
            "major_revision": [e.major_revision for e in entries],
            "minor_revision": [e.minor_revision for e in entries],
        },
        schema=ENTRIES_SCHEMA,
    )


def _polymer_batch(entries: tuple[RcsbEntry, ...]) -> pa.RecordBatch:
    rows: dict[str, list[object]] = {name: [] for name in POLYMER_ENTITIES_SCHEMA.names}
    for entry in entries:
        pub_date = date_of(entry.public_day)
        entry_ref = f"pdb:{entry.pdb_id}"
        for poly in entry.polymer_entities:
            canon = canonical_sequence(poly.sequence)
            mol_type = (
                _POLYMER_TYPE_MAP.get(poly.polymer_type, "other")
                if poly.polymer_type is not None
                else "other"
            )
            rows["_id"].append(f"pdb.entity:{entry.pdb_id}_{poly.entity_id}")
            rows["_public_on"].append(pub_date)
            rows["_public_precision"].append(Precision.DAY.value)
            rows["pdb_id"].append(entry.pdb_id)
            rows["entry_id"].append(entry_ref)
            rows["entity_id"].append(poly.entity_id)
            rows["sequence"].append(poly.sequence)
            rows["sequence_sha256"].append(sequence_sha256(poly.sequence))
            rows["length"].append(len(canon))
            rows["molecule_type"].append(mol_type)
            rows["taxon_ids"].append(
                None if poly.taxon_ids is None else list(poly.taxon_ids)
            )
            rows["uniprot_accessions"].append(list(poly.uniprot_accessions))
            rows["chain_ids"].append(list(poly.chain_ids))
            rows["description"].append(poly.description)
    return pa.RecordBatch.from_pydict(rows, schema=POLYMER_ENTITIES_SCHEMA)


def _ligands_batch(entries: tuple[RcsbEntry, ...]) -> pa.RecordBatch:
    rows: dict[str, list[object]] = {name: [] for name in LIGANDS_SCHEMA.names}
    for entry in entries:
        pub_date = date_of(entry.public_day)
        entry_ref = f"pdb:{entry.pdb_id}"
        for lig in entry.ligands:
            rows["_id"].append(
                f"pdb.ligand:{entry.pdb_id}_{lig.entity_id}_{lig.comp_id}"
            )
            rows["_public_on"].append(pub_date)
            rows["_public_precision"].append(Precision.DAY.value)
            rows["pdb_id"].append(entry.pdb_id)
            rows["entry_id"].append(entry_ref)
            rows["entity_id"].append(lig.entity_id)
            rows["comp_id"].append(lig.comp_id)
            rows["name"].append(lig.name)
            rows["formula"].append(lig.formula)
            rows["smiles"].append(lig.smiles)
            rows["inchi"].append(lig.inchi)
            rows["inchikey"].append(lig.inchikey)
    return pa.RecordBatch.from_pydict(rows, schema=LIGANDS_SCHEMA)


def _file_batch(target: _FileTarget, retrieved: Retrieved) -> pa.RecordBatch:
    return pa.RecordBatch.from_pydict(
        {
            "_id": [f"pdb.file:{target.pdb_id}:{target.file_kind}"],
            "_public_on": [date_of(target.public_day)],
            "_public_precision": [Precision.DAY.value],
            "pdb_id": [target.pdb_id],
            "entry_id": [f"pdb:{target.pdb_id}"],
            "file_kind": [target.file_kind],
            "major_revision": [target.major_revision],
            "minor_revision": [target.minor_revision],
            "content_sha256": [retrieved.content_sha256],
            "raw_sha256": [retrieved.raw_sha256],
            "raw_size": [retrieved.size],
        },
        schema=FILES_SCHEMA,
    )
