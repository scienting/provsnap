# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit and offline end-to-end tests for the built-in RCSB PDB adapter."""

import gzip
import json
import os
import random
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from fakes.stored_time import InMemoryStoredTime
from provsnap._clock import SystemClock
from provsnap._core.errors import (
    ColumnMismatchError,
    DuplicateKeyError,
    InvalidRecordValueError,
    Origin,
    PlanOverCeilingError,
    TypeMismatchError,
)
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._core.urls import ParsedUrl, origin_from_text, parse_https_url
from provsnap._engine.locking import RunParts, run_lock
from provsnap._engine.settings import read_settings
from provsnap._engine.verifying import read_table_run, verify_run
from provsnap._net.limiter import Politeness
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Request,
    Response,
)
from provsnap._store.disk import Access
from provsnap.sources.rcsb import RcsbAdapter
from provsnap.sources.rcsb.adapter import (
    BCIF_HOST,
    DATA_HOST,
    GRAPHQL_URL,
    HOLDINGS_PROBE_URL,
    SEARCH_HOST,
    SEARCH_URL,
    VERSIONED_HOST,
    bcif_url,
    graphql_body,
    holdings_status_url,
    plan_graphql_body,
    search_query_body,
    versioned_cif_url,
    weekly_releases,
)
from provsnap.sources.rcsb.responses import (
    read_graphql_entries,
    read_holdings_status,
    read_planned_entries,
    read_search_page,
)
from provsnap.testing import FakeContext, Scenario

UPDATE_ID = "2026_49"


def _sample_holdings(pdb_id: str = "4HHB", status: str = "CURRENT") -> bytes:
    return json.dumps(
        {
            "rcsb_id": pdb_id,
            "rcsb_repository_holdings_combined": {
                "status": status,
                "status_code": "REL" if status == "CURRENT" else "OBS",
            },
            "rcsb_repository_holdings_combined_entry_container_identifiers": {
                "entry_id": pdb_id,
                "rcsb_id": pdb_id,
                "update_id": UPDATE_ID,
            },
        }
    ).encode("utf-8")


def _sample_entry_full() -> dict[str, object]:
    return {
        "rcsb_id": "1BNA",
        "struct": {"title": "STRUCTURE OF A B-DNA DODECAMER"},
        "exptl": [{"method": "X-RAY DIFFRACTION"}],
        "rcsb_entry_info": {"resolution_combined": [1.9]},
        "rcsb_accession_info": {
            "initial_release_date": "1981-05-21T00:00:00Z",
            "deposit_date": "1981-01-26T00:00:00Z",
            "revision_date": "2024-02-07T00:00:00Z",
            "major_revision": 1,
            "minor_revision": 3,
            "status_code": "REL",
        },
        "polymer_entities": [
            {
                "rcsb_polymer_entity_container_identifiers": {
                    "entity_id": "1",
                    "auth_asym_ids": ["B", "A"],
                    "uniprot_ids": None,
                },
                "rcsb_polymer_entity": {"pdbx_description": "DNA dodecamer"},
                "entity_poly": {
                    "pdbx_seq_one_letter_code_can": "CGCGAATT\nCGCG",
                    "rcsb_entity_polymer_type": "DNA",
                },
                "rcsb_entity_source_organism": None,
            }
        ],
        "nonpolymer_entities": None,
    }


def test_url_helpers_and_weekly_releases() -> None:
    """Helper functions format versioned `mmcif`, `bcif`, holdings, and releases."""
    assert versioned_cif_url("pdb_00004hhb", 4, 3) == (
        "https://files-versioned.wwpdb.org/pdb_versioned/data/entries/"
        "hh/pdb_00004hhb/pdb_00004hhb_xyz_v4-3.cif.gz"
    )
    assert bcif_url("pdb_00004hhb") == "https://models.rcsb.org/4hhb.bcif.gz"
    assert bcif_url("pdb_10001abc") == "https://models.rcsb.org/pdb_10001abc.bcif.gz"
    assert (
        holdings_status_url("pdb_00004hhb")
        == "https://data.rcsb.org/rest/v1/holdings/status/4HHB"
    )
    releases = weekly_releases("2026_49")
    assert releases[-1].release == "2026_49"
    assert releases[-1].date == "2026-12-02"
    assert releases[0].date == "1976-05-19"


def test_strict_readers_reject_schema_drift_with_upstream_origin() -> None:
    """Extra or missing keys, duplicate keys, and bad types fail with UPSTREAM."""
    # Extra key on holdings
    extra_holdings = json.dumps(
        {
            "rcsb_id": "4HHB",
            "unexpected": 1,
            "rcsb_repository_holdings_combined": {"status": "CURRENT"},
            "rcsb_repository_holdings_combined_entry_container_identifiers": {
                "entry_id": "4HHB",
                "rcsb_id": "4HHB",
                "update_id": UPDATE_ID,
            },
        }
    ).encode("utf-8")
    with pytest.raises(ColumnMismatchError) as exc:
        read_holdings_status(extra_holdings)
    assert exc.value.origin is Origin.UPSTREAM

    # Duplicate key
    with pytest.raises(DuplicateKeyError) as dup:
        read_search_page(
            b'{"query_id":"a","query_id":"b","result_type":"entry","total_count":0}'
        )
    assert dup.value.origin is Origin.UPSTREAM

    # Bad result_type
    with pytest.raises(InvalidRecordValueError) as bad_type:
        read_search_page(
            b'{"query_id":"a","result_type":"polymer_entity","total_count":0}'
        )
    assert bad_type.value.origin is Origin.UPSTREAM

    # Missing required key in GraphQL planning
    with pytest.raises(ColumnMismatchError) as missing_key:
        read_planned_entries(b'{"data":{"entries":[{"rcsb_id":"4HHB"}]}}')
    assert missing_key.value.origin is Origin.UPSTREAM

    # NaN rejected
    with pytest.raises(InvalidRecordValueError) as nan_err:
        read_graphql_entries(b'{"data":{"entries":NaN}}')
    assert nan_err.value.origin is Origin.UPSTREAM

    # Wrong JSON root type
    with pytest.raises(TypeMismatchError) as type_err:
        read_graphql_entries(b"[]")
    assert type_err.value.origin is Origin.UPSTREAM


def test_read_graphql_entries_handles_dna_with_null_optionals() -> None:
    """Null organisms, UniProt IDs, and non-polymer entities parse cleanly."""
    payload = json.dumps({"data": {"entries": [_sample_entry_full()]}}).encode("utf-8")
    (entry,) = read_graphql_entries(payload)
    assert entry.pdb_id == "pdb_00001bna"
    assert entry.resolution_angstrom == 1.9
    assert entry.ligands == ()
    assert len(entry.polymer_entities) == 1
    poly = entry.polymer_entities[0]
    assert poly.sequence == "CGCGAATTCGCG"
    assert poly.chain_ids == ("A", "B")
    assert poly.taxon_ids is None
    assert poly.uniprot_accessions == ()


@pytest.mark.anyio
async def test_plan_refuses_unbounded_selection_and_handles_empty_search() -> None:
    """Neither ids nor window raises `PlanOverCeilingError`; 204 search is empty."""
    adapter = RcsbAdapter()
    unbounded_recipe = """\
name = "rcsb-all"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries"]
"""
    source = Scenario.source_from_recipe(RcsbAdapter, unbounded_recipe)
    scenario = Scenario(
        source=source,
        releases=weekly_releases(UPDATE_ID),
        answers={HOLDINGS_PROBE_URL: _sample_holdings()},
    )
    ctx = FakeContext(hosts=adapter.hosts, answers=scenario.answers)
    with pytest.raises(PlanOverCeilingError, match="entire archive"):
        await adapter.plan(ctx, source, scenario.pin)

    # Empty search (returns 204 when unanswered via custom context? Test 0 hits JSON)
    empty_window_recipe = """\
name = "rcsb-empty-win"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries"]

[source.select.public]
since = 2026-11-28
before = 2026-11-30
"""
    win_source = Scenario.source_from_recipe(RcsbAdapter, empty_window_recipe)
    win_scenario = Scenario(
        source=win_source,
        releases=weekly_releases(UPDATE_ID),
        answers={
            HOLDINGS_PROBE_URL: _sample_holdings(),
            (
                SEARCH_URL,
                search_query_body(
                    since="2026-11-28",
                    before="2026-11-30",
                    cutoff="2026-12-02",
                    start=0,
                ),
            ): json.dumps(
                {
                    "query_id": "q-empty",
                    "result_type": "entry",
                    "total_count": 0,
                }
            ).encode("utf-8"),
        },
    )
    win_ctx = FakeContext(hosts=adapter.hosts, answers=win_scenario.answers)
    plan = await adapter.plan(win_ctx, win_source, win_scenario.pin)
    assert plan.requests == ()
    assert dict(plan.missing) == {}


class _LocalRcsbTransport:
    """In-process transport answering RCSB endpoints for offline end-to-end lock."""

    def __init__(
        self, answers: dict[str | tuple[str, bytes], tuple[int, bytes]]
    ) -> None:
        self._answers = answers

    @asynccontextmanager
    async def send(self, request: Request) -> AsyncGenerator[Response]:
        parsed = parse_https_url(request.url)
        assert isinstance(parsed, ParsedUrl)
        hit = None
        if request.body is not None:
            hit = self._answers.get((parsed.text, request.body))
        if hit is None:
            hit = self._answers.get(parsed.text)
        status, data = (404, b"") if hit is None else hit

        async def _chunks() -> AsyncGenerator[bytes]:
            if data:
                yield data

        headers = (
            Headers()
            if parsed.origin.host == "models.rcsb.org"
            else Headers([("content-length", str(len(data)))])
        )
        yield Response(
            status=status,
            headers=headers,
            content_encoding=ContentEncoding.IDENTITY,
            body=_chunks(),
            attempts_used=1,
            url=parsed.text,
        )


@pytest.mark.anyio
async def test_offline_end_to_end_rcsb_lock_verify_and_read_table(
    tmp_path: Path,
) -> None:
    """Full engine lock, verify, and read_table on RCSB with CC0-1.0 verdict."""
    recipe_text = """\
name = "rcsb-e2e"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
ids = ["pdb_00001bna", "pdb_00001hhb"]
record_sets = ["entries", "polymer_entities", "files"]
files = ["mmcif", "bcif"]
"""
    recipe_path = tmp_path / "recipe.toml"
    recipe_path.write_text(recipe_text, encoding="utf-8")
    store_path = tmp_path / "store"
    lock_path = tmp_path / "snapshot.lock"

    ids = ("pdb_00001bna", "pdb_00001hhb")
    cif_bytes = gzip.compress(b"data_1BNA\n_entry.id 1BNA\n")
    bcif_bytes = gzip.compress(b"bcif-1bna")
    local_transport = _LocalRcsbTransport(
        {
            HOLDINGS_PROBE_URL: (200, _sample_holdings()),
            (GRAPHQL_URL, plan_graphql_body(ids)): (
                200,
                json.dumps(
                    {
                        "data": {
                            "entries": [
                                {
                                    "rcsb_id": "1BNA",
                                    "rcsb_accession_info": {
                                        "initial_release_date": "1981-05-21T00:00:00Z",
                                        "major_revision": 1,
                                        "minor_revision": 3,
                                    },
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            holdings_status_url("pdb_00001hhb"): (
                200,
                _sample_holdings("1HHB", "REMOVED"),
            ),
            (GRAPHQL_URL, graphql_body(("pdb_00001bna",))): (
                200,
                json.dumps({"data": {"entries": [_sample_entry_full()]}}).encode(
                    "utf-8"
                ),
            ),
            versioned_cif_url("pdb_00001bna", 1, 3): (200, cif_bytes),
            bcif_url("pdb_00001bna"): (200, bcif_bytes),
        }
    )

    environ = {
        "PROVSNAP_HOME": str(store_path),
        "PROVSNAP_HOST_LOCKS": str(tmp_path / "host-locks"),
    }
    settings = read_settings(environ)
    origins = []
    for host in (SEARCH_HOST, DATA_HOST, VERSIONED_HOST, BCIF_HOST):
        origin = origin_from_text(host)
        assert origin is not None
        origins.append(origin)
    parts = RunParts(
        clock=SystemClock(),
        stored=InMemoryStoredTime(),
        politeness=Politeness(),
        source=random.Random(42),  # noqa: S311 - deterministic test RNG
        local=dict.fromkeys(origins, local_transport),
        platform="linux",
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
    )

    result = await run_lock(
        recipe_path,
        environ=environ,
        settings=settings,
        parts=parts,
        output=lock_path,
    )
    assert result.verdict == "ok"
    assert result.reason_codes == ()

    # Verify offline against the store.
    report = await verify_run(lock_path, environ=environ, expect_id=result.snapshot_id)
    assert report.ok

    # Verify read_table on all three record sets.
    entries_tbl = await read_table_run(lock_path, "rcsb.entries", environ=environ)
    assert entries_tbl.num_rows == 1
    assert entries_tbl.column("_id").to_pylist() == ["pdb:pdb_00001bna"]
    assert entries_tbl.column("_license").to_pylist() == ["CC0-1.0"]

    poly_tbl = await read_table_run(lock_path, "rcsb.polymer_entities", environ=environ)
    assert poly_tbl.num_rows == 1
    assert poly_tbl.column("molecule_type").to_pylist() == ["dna"]
    assert poly_tbl.column("length").to_pylist() == [12]

    files_tbl = await read_table_run(lock_path, "rcsb.files", environ=environ)
    assert files_tbl.num_rows == 2
    assert files_tbl.column("file_kind").to_pylist() == ["bcif", "mmcif"]

    # Confirm lock missing accounting recorded `1HHB` as removed.
    parsed = read_lock(lock_path.read_bytes())
    assert parsed.content.sources[0].select.missing[0].id == "pdb_00001hhb"
    assert parsed.content.sources[0].select.missing[0].reason == "removed"
    # Confirm `rcsb.entries` and `rcsb.files` both have observed inputs.
    rs_map = {rs.name: rs for rs in parsed.content.record_sets}
    assert rs_map["rcsb.entries"].inputs == "observed"
    assert rs_map["rcsb.files"].inputs == "observed"
    assert rs_map["rcsb.files"].derived_from == ()
    assert record_set_digest(
        rs_map["rcsb.entries"].root_sha256,
        rs_map["rcsb.entries"].schema_sha256,
        next(
            lic.license_root_sha256
            for lic in parsed.licensing.record_sets
            if lic.name == "rcsb.entries"
        ),
    ).startswith("sha256:")
