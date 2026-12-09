# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in ChEMBL SQLite release adapter (`ChemblAdapter`, ADR 0036, ADR 0099)."""

import datetime as dt
from collections.abc import AsyncIterator, Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, override

import pyarrow as pa

from provsnap._core.dates import (
    Excluded,
    Outcome,
    Precision,
    Window,
    count_excluded,
    parse_window,
    public_interval,
    window_outcome,
)
from provsnap._core.errors import IntegrityError, InternalError, UpstreamError
from provsnap._core.model import thaw_object
from provsnap._core.queries import Query, query_schema, query_standard_values
from provsnap._core.recipe import Listed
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
    Release,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap.sources.chembl.responses import (
    KNOWN_RELEASES,
    parse_checksums,
    parse_sources_json,
    parse_status_json,
)

if TYPE_CHECKING:
    from provsnap._core.schema import Schema

__all__ = [
    "API_HOST",
    "DEFAULT_MAX_BYTES",
    "FILES_HOST",
    "HOSTS",
    "MAX_REQUESTS",
    "SOURCES_URL",
    "STATUS_URL",
    "ChemblAdapter",
    "archive_artifact_name",
    "archive_url",
    "checksums_url",
    "chembl_releases",
    "query_declaration",
]

API_HOST: Final = "https://www.ebi.ac.uk"
FILES_HOST: Final = "https://ftp.ebi.ac.uk"
HOSTS: Final = (FILES_HOST, API_HOST)

STATUS_URL: Final = f"{API_HOST}/chembl/api/data/status.json"
SOURCES_URL: Final = f"{API_HOST}/chembl/api/data/source.json?limit=1000"

MAX_REQUESTS: Final = 50
"""Default per-host request ceiling for `chembl`."""

DEFAULT_MAX_BYTES: Final = 16 * 1024 * 1024 * 1024
"""Default byte ceiling for `chembl` SQLite release archives (16 GiB)."""

_ARROW_TYPES: Final[Mapping[str, pa.DataType]] = {
    "bool": pa.bool_(),
    "int": pa.int64(),
    "float64": pa.float64(),
    "string": pa.string(),
    "date32": pa.date32(),
}


def archive_artifact_name(release: str) -> str:
    """Return the canonical SQLite tarball filename for a ChEMBL release.

    Args:
        release: Numeric ChEMBL release identifier (such as `"37"`).

    Returns:
        Filename such as `"chembl_37_sqlite.tar.gz"`.
    """
    return f"chembl_{release}_sqlite.tar.gz"


def checksums_url(release: str) -> str:
    """Return the HTTPS URL of a ChEMBL release's `checksums.txt`.

    Args:
        release: Numeric ChEMBL release identifier.

    Returns:
        HTTPS URL on `ftp.ebi.ac.uk`.
    """
    return (
        f"{FILES_HOST}/pub/databases/chembl/ChEMBLdb/releases/"
        f"chembl_{release}/checksums.txt"
    )


def archive_url(release: str) -> str:
    """Return the HTTPS URL of a ChEMBL release's SQLite `.tar.gz` archive.

    Args:
        release: Numeric ChEMBL release identifier.

    Returns:
        HTTPS URL on `ftp.ebi.ac.uk`.
    """
    return (
        f"{FILES_HOST}/pub/databases/chembl/ChEMBLdb/releases/"
        f"chembl_{release}/{archive_artifact_name(release)}"
    )


def chembl_releases(latest_release: str, latest_date: str) -> tuple[Release, ...]:
    """Build the sorted ChEMBL release listing up through `latest_release`.

    Args:
        latest_release: Latest release number observed from `status.json`.
        latest_date: ISO release date observed from `status.json`.

    Returns:
        Tuple of `Release` entries ordered by release date.
    """
    by_rel = dict(KNOWN_RELEASES)
    by_rel[latest_release] = latest_date
    latest_num = int(latest_release) if latest_release.isdigit() else 999999
    ordered = sorted(
        (
            Release(release=rel, date=date_str)
            for rel, date_str in by_rel.items()
            if not rel.isdigit() or int(rel) <= latest_num
        ),
        key=lambda item: (item.date, item.release),
    )
    return tuple(ordered)


def _arrow_type(type_name: str) -> pa.DataType:
    if type_name.startswith("list<"):
        inner = type_name.removeprefix("list<").removesuffix(">")
        return pa.list_(_ARROW_TYPES[inner])
    return _ARROW_TYPES[type_name]


def _opt_str(obj: Mapping[str, object], key: str) -> str | None:
    val = obj.get(key)
    return val if type(val) is str else None


def _opt_bool(obj: Mapping[str, object], key: str) -> bool | None:
    val = obj.get(key)
    return val if type(val) is bool else None


def _role_of(field_obj: Mapping[str, object]) -> ColumnRole | None:
    role_val = _opt_str(field_obj, "role")
    if role_val is None:
        return None
    return ColumnRole(
        role=role_val,
        unit=_opt_str(field_obj, "unit"),
        method=_opt_str(field_obj, "method"),
        basis=_opt_str(field_obj, "basis"),
        bound=_opt_str(field_obj, "bound"),
        accession=_opt_bool(field_obj, "accession"),
        ref_to=_opt_str(field_obj, "ref_to"),
        digest_of=_opt_str(field_obj, "digest_of"),
        molecule_type_column=_opt_str(field_obj, "molecule_type_column"),
    )


def query_declaration(query: Query) -> RecordSetDeclaration:
    """Build the `RecordSetDeclaration` for one normalized ChEMBL query.

    Args:
        query: Validated `Query` model from `source.options["queries"]`.

    Returns:
        `RecordSetDeclaration` with `tier="exact"` and `inputs="listed"`.
    """
    cols = [thaw_object(col) for col in query.columns]
    desc = query_schema(cols)
    arrow_fields = [
        pa.field(f.name, _arrow_type(f.type_name), nullable=f.nullable)
        for f in desc.fields
    ]
    raw_by_name: dict[str, Mapping[str, object]] = {
        "_id": {"role": "key"},
        "_public_on": {
            "role": "date.public",
            "basis": "publication year of the source document",
            "bound": "lower_bound",
            "accession": False,
        },
        **{str(col["name"]): col for col in cols},
    }
    roles: dict[str, ColumnRole] = {}
    for field in desc.fields:
        role = _role_of(raw_by_name.get(field.name, {}))
        if role is not None:
            roles[field.name] = role
    hashed = frozenset(f.name for f in desc.fields if f.hashed)
    return RecordSetDeclaration(
        schema=pa.schema(arrow_fields),
        roles=roles,
        hashed=hashed,
        id_prefix=query.id_prefix,
        tier="exact",
        inputs="listed",
        selected_by=None,
    )


def _queries_of(source: NormalizedSource) -> tuple[Query, ...]:
    raw = thaw_object(source.options)
    if not isinstance(raw, Mapping):
        msg = "chembl normalized options must be a mapping"
        raise InternalError(msg)
    items = raw.get("queries")
    if not isinstance(items, list) or not items:
        msg = "chembl normalized options must contain one query or more"
        raise InternalError(msg)
    return tuple(Query.model_validate(item) for item in items)


class ChemblAdapter(BaseAdapter):
    """Built-in source adapter for EMBL-EBI ChEMBL SQLite releases (ADR 0036)."""

    id: str = "chembl"
    hosts: tuple[str, ...] = HOSTS
    normalize_version: int = 1
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType({})
    selection: SelectionRule | None = None
    ceilings: Ceilings = Ceilings(
        max_requests=dict.fromkeys(HOSTS, MAX_REQUESTS),
        max_bytes=DEFAULT_MAX_BYTES,
    )

    def __init__(self) -> None:
        """Initialize per-run checksum and window-exclusion state."""
        self._expected_sha256: str | None = None
        self._window_excluded: Excluded | None = None

    @property
    def window_excluded(self) -> Excluded | None:
        """Window exclusion counts collected while normalizing query rows."""
        return self._window_excluded

    def record_sets_for(
        self, source: NormalizedSource
    ) -> Mapping[str, RecordSetDeclaration]:
        """Build dynamic `RecordSetDeclaration` entries for every query in `source`.

        Args:
            source: Normalized `chembl` source carrying `options["queries"]`.

        Returns:
            Mapping from `chembl.<query_name>` to its `RecordSetDeclaration`.
        """
        return {
            f"chembl.{query.name}": query_declaration(query)
            for query in _queries_of(source)
        }

    async def load_listed(self, context: AdapterContext) -> Listed:
        """Fetch ChEMBL's `src_id` table before normalizing query source filters.

        Args:
            context: The adapter's context.

        Returns:
            `Listed(chembl_src_ids=...)`.
        """
        retrieved = await context.read_api(SOURCES_URL)
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "ChEMBL source.json returned no body"
            raise InternalError(msg)
        return Listed(chembl_src_ids=parse_sources_json(retrieved.body))

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read ChEMBL's latest release status and return the release listing.

        Args:
            context: The adapter's context.
            source: The normalized `chembl` source.

        Returns:
            `Resolution` listing historical releases through the latest release.
        """
        _ = source
        retrieved = await context.read_api(STATUS_URL)
        if retrieved.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "ChEMBL status.json returned no body"
            raise InternalError(msg)
        status = parse_status_json(retrieved.body)
        return Resolution(
            releases=chembl_releases(status.release, status.release_date),
            upstream_state=status.raw_version,
        )

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Fetch `checksums.txt` for the pinned release and plan the archive download.

        Args:
            context: The adapter's context.
            source: The normalized `chembl` source.
            pin: Resolved release pin.

        Returns:
            Single-file `Plan` pinning `chembl_<release>_sqlite.tar.gz`.
        """
        _ = source
        if pin.release is None:
            msg = "a chembl pin must resolve to a numbered release"
            raise InternalError(msg)
        self._expected_sha256 = None
        self._window_excluded = None
        artifact = archive_artifact_name(pin.release)
        cs_res = await context.read_api(checksums_url(pin.release))
        if cs_res.body is None:  # pragma: no cover - `read_api` returns bytes
            msg = "ChEMBL checksums.txt returned no body"
            raise InternalError(msg)
        checksums = parse_checksums(cs_res.body)
        expected = checksums.get(artifact)
        if expected is None:
            msg = f"ChEMBL checksums.txt does not list {artifact}"
            raise UpstreamError(msg)
        self._expected_sha256 = expected
        request = PlannedRequest(
            url=archive_url(pin.release),
            response_class=ResponseClass.FILE,
            normalized=True,
            artifact=artifact,
            size=None,
        )
        return Plan(requests=(request,), missing={})

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Verify the archive digest and run every recipe query under the SQL sandbox.

        Args:
            context: The adapter's context supporting `query_sqlite`.
            source: The normalized `chembl` source.
            retrieved: The downloaded ChEMBL SQLite `.tar.gz` artifact.

        Yields:
            `(record_set_name, RecordBatch)` pairs matching each declared query.
        """
        if (
            self._expected_sha256 is not None
            and retrieved.raw_sha256 != self._expected_sha256
        ):
            msg = "ChEMBL release archive SHA-256 does not match upstream checksums.txt"
            raise IntegrityError(msg)
        query_fn = getattr(context, "query_sqlite", None)
        if not callable(query_fn):
            msg = "adapter context lacks query_sqlite capability for chembl"
            raise InternalError(msg)

        queries = _queries_of(source)
        decls = {q.name: query_declaration(q) for q in queries}
        specs: list[tuple[str, str, Schema]] = [
            (q.name, q.sql, decls[q.name].description) for q in queries
        ]
        raw_results = await query_fn(retrieved, specs)
        if not isinstance(raw_results, Mapping):
            msg = "query_sqlite returned something other than a mapping"
            raise InternalError(msg)
        window = (
            None
            if source.window is None
            else parse_window(source.window.since, source.window.before)
        )
        outcomes: list[Outcome] = []
        wanted = frozenset(source.record_sets)
        for query in queries:
            if query.name not in wanted:
                continue
            rows = raw_results.get(query.name, [])
            kept = _filter_query_rows(query, rows, window, outcomes)
            if kept:
                yield (
                    f"chembl.{query.name}",
                    _query_batch(kept, decls[query.name].schema),
                )
        if window is not None:
            self._window_excluded = count_excluded(outcomes)


def _filter_query_rows(
    query: Query,
    rows: Sequence[Mapping[str, object]],
    window: Window | None,
    outcomes: list[Outcome],
) -> list[dict[str, object]]:
    kept: list[dict[str, object]] = []
    for row in rows:
        if not query.passes(row):
            continue
        std = query_standard_values(query.id_prefix, query.key, query.public_year, row)
        pub_str = std["_public_on"]
        pub_prec = str(std["_public_precision"])
        if window is not None:
            interval = public_interval(
                None if pub_str is None else str(pub_str),
                Precision(pub_prec),
            )
            outcome = window_outcome(interval, window)
            outcomes.append(outcome)
            if outcome is not Outcome.PASS:
                continue
        pub_date = None if pub_str is None else dt.date.fromisoformat(str(pub_str))
        kept.append(
            {
                **row,
                "_id": str(std["_id"]),
                "_public_on": pub_date,
                "_public_precision": pub_prec,
            }
        )
    return kept


def _query_batch(
    rows: Sequence[Mapping[str, object]], schema: pa.Schema
) -> pa.RecordBatch:
    columns = {name: [row.get(name) for row in rows] for name in schema.names}
    return pa.RecordBatch.from_pydict(columns, schema=schema)
