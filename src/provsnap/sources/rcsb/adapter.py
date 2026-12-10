# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in RCSB PDB adapter (`RcsbAdapter`, ADR 0093, ADR 0107)."""

import datetime as dt
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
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
from provsnap._core.ids import is_csm_id
from provsnap._core.values import date_of, parse_date_string
from provsnap.sources import (
    AdapterContext,
    BaseAdapter,
    Ceilings,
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
from provsnap.sources.rcsb.queries import (
    SEARCH_PAGE_SIZE,
    graphql_body,
    plan_graphql_body,
    search_query_body,
)
from provsnap.sources.rcsb.responses import (
    PlannedEntry,
    read_graphql_entries,
    read_holdings_status,
    read_planned_entries,
    read_search_page,
)
from provsnap.sources.rcsb.schemas import (
    ASSEMBLIES,
    ASSEMBLIES_SCHEMA,
    BINDING_AFFINITIES,
    BINDING_AFFINITIES_SCHEMA,
    CITATIONS,
    CITATIONS_SCHEMA,
    ENTRIES,
    ENTRIES_SCHEMA,
    FILES,
    FILES_SCHEMA,
    LIGANDS,
    LIGANDS_SCHEMA,
    NONPOLYMER_INSTANCES,
    NONPOLYMER_INSTANCES_SCHEMA,
    POLYMER_ENTITIES,
    POLYMER_ENTITIES_SCHEMA,
    POLYMER_INSTANCES,
    POLYMER_INSTANCES_SCHEMA,
    RECORD_SET_DECLARATIONS,
    assemblies_batch,
    binding_affinities_batch,
    citations_batch,
    entries_batch,
    file_batch,
    ligands_batch,
    nonpolymer_instances_batch,
    polymer_batch,
    polymer_instances_batch,
)

__all__ = [
    "ASSEMBLIES",
    "ASSEMBLIES_SCHEMA",
    "BATCH_SIZE",
    "BCIF_HOST",
    "BINDING_AFFINITIES",
    "BINDING_AFFINITIES_SCHEMA",
    "CITATIONS",
    "CITATIONS_SCHEMA",
    "DATA_HOST",
    "ENTRIES",
    "ENTRIES_SCHEMA",
    "FILES",
    "FILES_HOST",
    "FILES_SCHEMA",
    "GRAPHQL_URL",
    "HOLDINGS_PROBE_URL",
    "LIGANDS",
    "LIGANDS_SCHEMA",
    "MAX_BYTES",
    "MAX_REQUESTS",
    "NONPOLYMER_INSTANCES",
    "NONPOLYMER_INSTANCES_SCHEMA",
    "POLYMER_ENTITIES",
    "POLYMER_ENTITIES_SCHEMA",
    "POLYMER_INSTANCES",
    "POLYMER_INSTANCES_SCHEMA",
    "SEARCH_HOST",
    "SEARCH_PAGE_SIZE",
    "SEARCH_URL",
    "VERSIONED_HOST",
    "RcsbAdapter",
    "assembly_cif_url",
    "bcif_url",
    "ccd_cif_url",
    "csm_cif_url",
    "graphql_body",
    "holdings_status_url",
    "plan_graphql_body",
    "search_query_body",
    "sf_cif_url",
    "validation_cif_url",
    "validation_xml_url",
    "versioned_cif_url",
    "weekly_releases",
]

SEARCH_HOST: Final = "https://search.rcsb.org"
DATA_HOST: Final = "https://data.rcsb.org"
VERSIONED_HOST: Final = "https://files-versioned.wwpdb.org"
BCIF_HOST: Final = "https://models.rcsb.org"
FILES_HOST: Final = "https://files.rcsb.org"

HOSTS: Final = (SEARCH_HOST, DATA_HOST, VERSIONED_HOST, BCIF_HOST, FILES_HOST)

SEARCH_URL: Final = f"{SEARCH_HOST}/rcsbsearch/v2/query"
GRAPHQL_URL: Final = f"{DATA_HOST}/graphql"
HOLDINGS_PROBE_URL: Final = f"{DATA_HOST}/rest/v1/holdings/status/4HHB"

JSON_CONTENT_TYPE: Final = "application/json"

BATCH_SIZE: Final = 300
"""Maximum entry IDs sent in a single GraphQL batch."""

MAX_REQUESTS: Final = 500
"""Default per-host request ceiling for `rcsb`."""

MAX_BYTES: Final = 4 * 1024 * 1024 * 1024
"""Default byte ceiling for `rcsb` file downloads (4 GiB)."""

FIRST_RELEASE_WEDNESDAY: Final = dt.date(1976, 5, 19)
"""First wwPDB Wednesday release date covered by `weekly_releases`."""

_METADATA_RECORD_SETS: Final = frozenset(
    {
        "entries",
        "polymer_entities",
        "ligands",
        "assemblies",
        "binding_affinities",
        "nonpolymer_instances",
        "polymer_instances",
        "citations",
    }
)
_NO_CONTENT: Final = 204
_NOT_FOUND: Final = 404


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


def _api_entry_id(pdb_id: str) -> str:
    if pdb_id.startswith("pdb_0000"):
        return pdb_id[8:].upper()
    return pdb_id


def holdings_status_url(pdb_id: str) -> str:
    """Return the holdings status URL for one canonical RCSB ID.

    Args:
        pdb_id: Canonical extended PDB or CSM ID.

    Returns:
        The HTTPS URL on `data.rcsb.org`.
    """
    return f"{DATA_HOST}/rest/v1/holdings/status/{_api_entry_id(pdb_id)}"


def versioned_cif_url(pdb_id: str, major: int, minor: int) -> str:
    """Return the immutable wwPDB versioned mmCIF URL for an entry revision.

    Args:
        pdb_id: Canonical extended PDB ID (`pdb_0000xxxx` or `pdb_0001xxxx`).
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


def csm_cif_url(pdb_id: str) -> str:
    """Return the ModelServer mmCIF URL for one Computed Structure Model ID.

    Args:
        pdb_id: Canonical CSM ID (`AF_*` or `MA_*`).

    Returns:
        The HTTPS URL on `models.rcsb.org`.
    """
    return f"{BCIF_HOST}/{pdb_id}.cif.gz"


def bcif_url(pdb_id: str) -> str:
    """Return the ModelServer BinaryCIF URL for one canonical RCSB ID.

    Args:
        pdb_id: Canonical extended PDB or CSM ID.

    Returns:
        The HTTPS URL on `models.rcsb.org`.
    """
    name = pdb_id.removeprefix("pdb_0000")
    return f"{BCIF_HOST}/{name}.bcif.gz"


def assembly_cif_url(pdb_id: str, assembly_id: str) -> str:
    """Return the biological assembly mmCIF URL on `files.rcsb.org`.

    Args:
        pdb_id: Canonical extended PDB ID.
        assembly_id: Biological assembly identifier (e.g. `"1"`).

    Returns:
        The HTTPS URL on `files.rcsb.org`.
    """
    return f"{FILES_HOST}/download/{_api_entry_id(pdb_id)}-assembly{assembly_id}.cif.gz"


def sf_cif_url(pdb_id: str) -> str:
    """Return the structure-factor mmCIF URL on `files.rcsb.org`.

    Args:
        pdb_id: Canonical extended PDB ID.

    Returns:
        The HTTPS URL on `files.rcsb.org`.
    """
    return f"{FILES_HOST}/download/{_api_entry_id(pdb_id)}-sf.cif.gz"


def validation_cif_url(pdb_id: str) -> str:
    """Return the wwPDB validation report mmCIF URL on `files.rcsb.org`.

    Args:
        pdb_id: Canonical extended PDB ID.

    Returns:
        The HTTPS URL on `files.rcsb.org`.
    """
    api_lower = _api_entry_id(pdb_id).lower()
    mid2 = pdb_id[-3:-1]
    return (
        f"{FILES_HOST}/pub/pdb/validation_reports/"
        f"{mid2}/{api_lower}/{api_lower}_validation.cif.gz"
    )


def validation_xml_url(pdb_id: str) -> str:
    """Return the wwPDB validation report XML URL on `files.rcsb.org`.

    Args:
        pdb_id: Canonical extended PDB ID.

    Returns:
        The HTTPS URL on `files.rcsb.org`.
    """
    api_lower = _api_entry_id(pdb_id).lower()
    mid2 = pdb_id[-3:-1]
    return (
        f"{FILES_HOST}/pub/pdb/validation_reports/"
        f"{mid2}/{api_lower}/{api_lower}_validation.xml.gz"
    )


def ccd_cif_url(comp_id: str) -> str:
    """Return the Chemical Component Dictionary (CCD) CIF URL on `files.rcsb.org`.

    Args:
        comp_id: Chemical component identifier (including 5-character+ CCD IDs).

    Returns:
        The HTTPS URL on `files.rcsb.org`.
    """
    return f"{FILES_HOST}/ligands/download/{comp_id}.cif"


@dataclass(frozen=True, slots=True)
class _FileTarget:
    record_id: str
    pdb_id: str
    provenance_source: str
    file_kind: str
    file_qualifier: str | None
    public_day: int
    major_revision: int
    minor_revision: int


@dataclass(frozen=True, slots=True)
class _DiscoveryResult:
    candidates: tuple[str, ...]
    filtered_out: tuple[str, ...]
    return_type: str
    matched_sub_ids: frozenset[tuple[str, str]] | None


class RcsbAdapter(BaseAdapter):
    """Built-in source adapter for the RCSB Protein Data Bank (ADR 0093, ADR 0107)."""

    id: str = "rcsb"
    hosts: tuple[str, ...] = HOSTS
    normalize_version: int = 2
    record_sets: Mapping[str, RecordSetDeclaration] = RECORD_SET_DECLARATIONS
    selection: SelectionRule | None = None
    ceilings: Ceilings = Ceilings(
        max_requests=dict.fromkeys(HOSTS, MAX_REQUESTS),
        max_bytes=MAX_BYTES,
    )

    def __init__(self) -> None:
        """Initialize per-run file metadata and Search API scoping indexes."""
        self._file_targets: dict[str, _FileTarget] = {}
        self._return_type: str = "entry"
        self._matched_sub_ids: frozenset[tuple[str, str]] | None = None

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
        """Discover or inspect candidate RCSB IDs and plan batched fetches.

        Args:
            context: The adapter's context.
            source: The normalized `rcsb` source.
            pin: The resolved weekly pin.

        Returns:
            The planned GraphQL metadata batches, optional structure/artifact
            file downloads, missing IDs, and window exclusion counts.
        """
        cutoff_day = _cutoff_day(pin)
        cutoff_iso = date_of(cutoff_day).isoformat()
        discovery = await _discover_candidates(context, source, cutoff_iso)
        self._return_type = discovery.return_type
        self._matched_sub_ids = discovery.matched_sub_ids

        found_meta = await _fetch_planned_meta(context, discovery.candidates)

        window = (
            None
            if source.window is None
            else parse_window(source.window.since, source.window.before)
        )
        missing: dict[str, MissingReason] = dict.fromkeys(
            discovery.filtered_out, "not_found"
        )
        selected, outcomes = await _filter_planned_entries(
            context,
            source,
            discovery.candidates,
            found_meta,
            cutoff_day=cutoff_day,
            window=window,
            missing=missing,
        )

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
        want_metadata = bool(set(source.record_sets) & _METADATA_RECORD_SETS)
        selected_ids = tuple(entry.pdb_id for entry in selected)
        if want_metadata and selected_ids:
            for start in range(0, len(selected_ids), BATCH_SIZE):
                batch = selected_ids[start : start + BATCH_SIZE]
                requests.append(
                    PlannedRequest(
                        url=GRAPHQL_URL,
                        response_class=ResponseClass.API,
                        normalized=True,
                        body=graphql_body(batch, record_sets=source.record_sets),
                        content_type=JSON_CONTENT_TYPE,
                    )
                )
        if "files" in source.record_sets:
            file_kinds = _file_kinds(source)
            self._plan_files(requests, selected, file_kinds)
        return requests

    def _plan_files(
        self,
        requests: list[PlannedRequest],
        selected: list[PlannedEntry],
        file_kinds: tuple[str, ...],
    ) -> None:
        matched_assemblies = (
            self._matched_sub_ids if self._return_type == "assembly" else None
        )
        for entry in selected:
            for kind in file_kinds:
                if kind == "ccd_cif":
                    continue
                for req, target in _entry_file_requests(
                    entry, kind, matched_assemblies=matched_assemblies
                ):
                    requests.append(req)
                    self._file_targets[req.url] = target
        if "ccd_cif" in file_kinds:
            ccd_first_entry: dict[str, PlannedEntry] = {}
            for entry in selected:
                for comp_id in entry.comp_ids:
                    if comp_id not in ccd_first_entry:
                        ccd_first_entry[comp_id] = entry
            for comp_id in sorted(ccd_first_entry):
                owner = ccd_first_entry[comp_id]
                url = ccd_cif_url(comp_id)
                req = PlannedRequest(
                    url=url,
                    response_class=ResponseClass.FILE,
                    normalized=True,
                    size=None,
                )
                target = _FileTarget(
                    record_id=f"pdb.file:ccd:{comp_id}",
                    pdb_id=owner.pdb_id,
                    provenance_source="PDB",
                    file_kind="ccd_cif",
                    file_qualifier=comp_id,
                    public_day=owner.public_day,
                    major_revision=1,
                    minor_revision=0,
                )
                requests.append(req)
                self._file_targets[url] = target

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Normalize one GraphQL batch or one downloaded structure/artifact file.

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
            yield (
                FILES,
                file_batch(
                    record_id=target.record_id,
                    pdb_id=target.pdb_id,
                    provenance_source=target.provenance_source,
                    file_kind=target.file_kind,
                    file_qualifier=target.file_qualifier,
                    public_day=target.public_day,
                    major_revision=target.major_revision,
                    minor_revision=target.minor_revision,
                    retrieved=retrieved,
                ),
            )
            return
        if retrieved.body is None:
            msg = "RCSB GraphQL response carries no body"
            raise InternalError(msg)
        entries = read_graphql_entries(retrieved.body)
        for pair in _normalize_graphql_entries(
            entries,
            wanted=frozenset(source.record_sets),
            return_type=self._return_type,
            matched_sub_ids=self._matched_sub_ids,
        ):
            yield pair


def _cutoff_day(pin: Pin) -> int:
    if pin.as_of is not None:
        return parse_date_string(pin.as_of)
    if pin.release is not None:
        return parse_date_string(_update_id_date(pin.release).isoformat())
    msg = "an rcsb pin must state either as_of or release"
    raise InternalError(msg)


def _normalize_graphql_entries(
    entries: tuple[object, ...],
    *,
    wanted: frozenset[str],
    return_type: str,
    matched_sub_ids: frozenset[tuple[str, str]] | None,
) -> list[tuple[str, pa.RecordBatch]]:
    from provsnap.sources.rcsb.responses import RcsbEntry  # noqa: PLC0415

    typed_entries = tuple(e for e in entries if isinstance(e, RcsbEntry))
    matched_polymers = matched_sub_ids if return_type == "polymer_entity" else None
    matched_nonpolymers = (
        matched_sub_ids if return_type == "non_polymer_entity" else None
    )
    matched_assemblies = matched_sub_ids if return_type == "assembly" else None

    builders = (
        ("entries", ENTRIES, lambda: entries_batch(typed_entries)),
        (
            "polymer_entities",
            POLYMER_ENTITIES,
            lambda: polymer_batch(typed_entries, matched_entities=matched_polymers),
        ),
        (
            "ligands",
            LIGANDS,
            lambda: ligands_batch(typed_entries, matched_entities=matched_nonpolymers),
        ),
        (
            "assemblies",
            ASSEMBLIES,
            lambda: assemblies_batch(
                typed_entries, matched_assemblies=matched_assemblies
            ),
        ),
        (
            "binding_affinities",
            BINDING_AFFINITIES,
            lambda: binding_affinities_batch(typed_entries),
        ),
        (
            "nonpolymer_instances",
            NONPOLYMER_INSTANCES,
            lambda: nonpolymer_instances_batch(
                typed_entries, matched_entities=matched_nonpolymers
            ),
        ),
        (
            "polymer_instances",
            POLYMER_INSTANCES,
            lambda: polymer_instances_batch(
                typed_entries, matched_entities=matched_polymers
            ),
        ),
        ("citations", CITATIONS, lambda: citations_batch(typed_entries)),
    )
    out: list[tuple[str, pa.RecordBatch]] = []
    for short, full_name, make_batch in builders:
        if short not in wanted:
            continue
        batch = make_batch()
        if batch.num_rows > 0:
            out.append((full_name, batch))
    return out


async def _filter_planned_entries(  # noqa: PLR0913 - explicit filter inputs
    context: AdapterContext,
    source: NormalizedSource,
    candidates: tuple[str, ...],
    found_meta: Mapping[str, PlannedEntry],
    *,
    cutoff_day: int,
    window: object,
    missing: dict[str, MissingReason],
) -> tuple[list[PlannedEntry], list[Outcome]]:
    from provsnap._core.dates import Window  # noqa: PLC0415

    parsed_window = window if isinstance(window, Window) else None
    selected: list[PlannedEntry] = []
    outcomes: list[Outcome] = []
    for pdb_id in candidates:
        meta = found_meta.get(pdb_id)
        if meta is None:
            missing[pdb_id] = await _classify_absent(context, pdb_id)
            continue
        if not _source_allowed(source, meta.provenance_source):
            if source.ids is not None:
                missing[pdb_id] = "not_found"
            continue
        if meta.public_day > cutoff_day:
            if source.ids is not None:
                missing[pdb_id] = "after_pin"
            continue
        if parsed_window is not None:
            outcome = window_outcome(
                public_interval(meta.public_day, Precision.DAY), parsed_window
            )
            outcomes.append(outcome)
            if outcome is not Outcome.PASS:
                if source.ids is not None:
                    missing[pdb_id] = "outside_window"
                continue
        selected.append(meta)
    return selected, outcomes


def _as_str_mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return {str(k): v for k, v in value.items()}


def _search_options(
    source: NormalizedSource,
) -> tuple[
    str,
    tuple[str, ...],
    dict[str, object] | None,
    tuple[dict[str, object], ...] | None,
    str | None,
]:
    opts = source.options
    raw_return = opts.get("return_type")
    return_type = str(raw_return) if isinstance(raw_return, str) else "entry"

    raw_ct = opts.get("results_content_type")
    if isinstance(raw_ct, (tuple, list)) and raw_ct:
        content_types = tuple(str(x) for x in raw_ct)
    else:
        content_types = ("experimental",)

    filters = _as_str_mapping(opts.get("filters"))

    raw_sim = opts.get("similarity")
    similarity: tuple[dict[str, object], ...] | None = None
    if isinstance(raw_sim, (tuple, list)) and raw_sim:
        clauses = [m for item in raw_sim if (m := _as_str_mapping(item)) is not None]
        if clauses:
            similarity = tuple(clauses)

    raw_q = opts.get("query")
    raw_query = raw_q if isinstance(raw_q, str) else None

    return return_type, content_types, filters, similarity, raw_query


def _source_allowed(source: NormalizedSource, provenance_source: str) -> bool:
    raw = source.options.get("sources")
    if not isinstance(raw, Mapping):
        return True
    include = raw.get("include")
    if isinstance(include, (tuple, list)):
        return provenance_source in include
    exclude = raw.get("exclude")
    if isinstance(exclude, (tuple, list)):
        return provenance_source not in exclude
    return True


async def _paginate_search(  # noqa: PLR0913 - explicit Search API parameters
    context: AdapterContext,
    source: NormalizedSource,
    *,
    cutoff_iso: str,
    return_type: str,
    content_types: tuple[str, ...],
    filters: Mapping[str, object] | None,
    similarity: tuple[Mapping[str, object], ...] | None,
    raw_query: str | None,
) -> tuple[set[str], set[tuple[str, str]]]:
    discovered: set[str] = set()
    sub_ids: set[tuple[str, str]] = set()
    start = 0
    while True:
        body = search_query_body(
            since=None if source.window is None else source.window.since,
            before=None if source.window is None else source.window.before,
            cutoff=cutoff_iso,
            start=start,
            return_type=return_type,
            results_content_type=content_types,
            filters=filters,
            similarity=similarity,
            raw_query=raw_query,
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
        discovered.update(page.pdb_ids)
        sub_ids.update(
            (pid, sub) for pid, sub in page.matched_sub_ids if sub is not None
        )
        page_size = (
            len(page.matched_sub_ids) if page.matched_sub_ids else len(page.pdb_ids)
        )
        start += page_size
        if start >= page.total_count:
            break
    return discovered, sub_ids


async def _discover_candidates(
    context: AdapterContext, source: NormalizedSource, cutoff_iso: str
) -> _DiscoveryResult:
    return_type, content_types, filters, similarity, raw_query = _search_options(source)
    has_search = bool(filters) or bool(similarity) or raw_query is not None

    if source.ids is not None and not has_search:
        return _DiscoveryResult(
            candidates=source.ids,
            filtered_out=(),
            return_type=return_type,
            matched_sub_ids=None,
        )

    if source.ids is None and source.window is None and not has_search:
        msg = (
            "an rcsb selection without ids, a public date window, or a search"
            " query would crawl the entire archive"
        )
        raise PlanOverCeilingError(msg)

    discovered, sub_ids = await _paginate_search(
        context,
        source,
        cutoff_iso=cutoff_iso,
        return_type=return_type,
        content_types=content_types,
        filters=filters,
        similarity=similarity,
        raw_query=raw_query,
    )
    matched_sub = frozenset(sub_ids) if return_type != "entry" else None
    if source.ids is not None:
        kept = tuple(pid for pid in source.ids if pid in discovered)
        dropped = tuple(pid for pid in source.ids if pid not in discovered)
        return _DiscoveryResult(
            candidates=kept,
            filtered_out=dropped,
            return_type=return_type,
            matched_sub_ids=matched_sub,
        )
    return _DiscoveryResult(
        candidates=tuple(sorted(discovered)),
        filtered_out=(),
        return_type=return_type,
        matched_sub_ids=matched_sub,
    )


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
    if is_csm_id(pdb_id):
        return "not_found"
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
    if isinstance(raw, (tuple, list)):
        return tuple(str(kind) for kind in raw)
    return ()


def _has_diffraction(methods: tuple[str, ...]) -> bool:
    return any(
        "X-RAY" in m.upper() or "NEUTRON DIFFRACTION" in m.upper() for m in methods
    )


_EXPERIMENTAL_SINGLE_URL: Final = {
    "validation_cif": validation_cif_url,
    "validation_xml": validation_xml_url,
}


def _entry_file_requests(
    entry: PlannedEntry,
    kind: str,
    *,
    matched_assemblies: frozenset[tuple[str, str]] | None,
) -> list[tuple[PlannedRequest, _FileTarget]]:
    csm = is_csm_id(entry.pdb_id)
    if kind == "mmcif":
        url = (
            csm_cif_url(entry.pdb_id)
            if csm
            else versioned_cif_url(
                entry.pdb_id, entry.major_revision, entry.minor_revision
            )
        )
        return [_make_file_pair(entry, kind, url)]
    if kind == "bcif":
        return [_make_file_pair(entry, kind, bcif_url(entry.pdb_id))]
    if csm:
        return []
    if kind == "assembly_mmcif":
        return [
            _make_file_pair(
                entry, kind, assembly_cif_url(entry.pdb_id, aid), qualifier=aid
            )
            for aid in entry.assembly_ids
            if matched_assemblies is None or (entry.pdb_id, aid) in matched_assemblies
        ]
    if kind == "sf_cif":
        return (
            [_make_file_pair(entry, kind, sf_cif_url(entry.pdb_id))]
            if _has_diffraction(entry.experimental_methods)
            else []
        )
    url_builder = _EXPERIMENTAL_SINGLE_URL.get(kind)
    if url_builder is not None:
        return [_make_file_pair(entry, kind, url_builder(entry.pdb_id))]
    msg = f"unsupported rcsb file kind: {kind!r}"
    raise InternalError(msg)


def _make_file_pair(
    entry: PlannedEntry,
    kind: str,
    url: str,
    *,
    qualifier: str | None = None,
) -> tuple[PlannedRequest, _FileTarget]:
    record_id = (
        f"pdb.file:{entry.pdb_id}:{kind}"
        if qualifier is None
        else f"pdb.file:{entry.pdb_id}:{kind}:{qualifier}"
    )
    req = PlannedRequest(
        url=url,
        response_class=ResponseClass.FILE,
        normalized=True,
        size=None,
    )
    target = _FileTarget(
        record_id=record_id,
        pdb_id=entry.pdb_id,
        provenance_source=entry.provenance_source,
        file_kind=kind,
        file_qualifier=qualifier,
        public_day=entry.public_day,
        major_revision=entry.major_revision,
        minor_revision=entry.minor_revision,
    )
    return req, target
