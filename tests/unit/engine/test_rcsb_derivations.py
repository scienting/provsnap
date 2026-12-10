# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""End-to-end engine derivation tests for `rcsb` analysis Parquet tables."""

import json
import os
import random
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from fakes.stored_time import InMemoryStoredTime
from provsnap._clock import SystemClock
from provsnap._core.urls import ParsedUrl, origin_from_text, parse_https_url
from provsnap._engine.deriving import derive_run
from provsnap._engine.exporting import export_run
from provsnap._engine.locking import RunParts, run_lock
from provsnap._engine.settings import read_settings
from provsnap._engine.verifying import read_table_run, verify_run
from provsnap._net.limiter import Politeness
from provsnap._ports import ContentEncoding, Headers, Request, Response
from provsnap._store.disk import Access
from provsnap.cli.commands import _derive_params
from provsnap.sources.rcsb.adapter import (
    BCIF_HOST,
    DATA_HOST,
    FILES_HOST,
    GRAPHQL_URL,
    HOLDINGS_PROBE_URL,
    SEARCH_HOST,
    VERSIONED_HOST,
    graphql_body,
    plan_graphql_body,
)

UPDATE_ID = "2026_49"


class _LocalTransport:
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

        yield Response(
            status=status,
            headers=Headers([("content-length", str(len(data)))]),
            content_encoding=ContentEncoding.IDENTITY,
            body=_chunks(),
            attempts_used=1,
            url=parsed.text,
        )


def test_cli_derive_params_accepts_rcsb_transforms() -> None:
    """CLI `_derive_params` accepts all three RCSB derivation transforms."""
    for name in ("rcsb_complex_table", "rcsb_protein_ml_table", "rcsb_pubchem_join"):
        transform, params = _derive_params(
            transform=name,
            since=None,
            before=None,
            allow_license=None,
            mode=None,
            chembl_aid=None,
        )
        assert transform == name
        assert params == {}


@pytest.mark.anyio
async def test_rcsb_complex_and_protein_ml_derivations_end_to_end(
    tmp_path: Path,
) -> None:
    """Lock RCSB v2 tables, derive complexes + protein ML tables, and export."""
    recipe_text = """\
name = "rcsb-derive-e2e"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
ids = ["pdb_00004hhb"]
record_sets = [
    "entries",
    "polymer_entities",
    "ligands",
    "assemblies",
    "binding_affinities",
    "nonpolymer_instances",
    "polymer_instances",
]
"""
    recipe_path = tmp_path / "recipe.toml"
    recipe_path.write_text(recipe_text, encoding="utf-8")
    store_path = tmp_path / "store"
    parent_lock = tmp_path / "parent.lock"

    ids = ("pdb_00004hhb",)
    rsets = (
        "assemblies",
        "binding_affinities",
        "entries",
        "ligands",
        "nonpolymer_instances",
        "polymer_entities",
        "polymer_instances",
    )
    holdings = json.dumps(
        {
            "rcsb_id": "4HHB",
            "rcsb_repository_holdings_combined": {"status": "CURRENT"},
            "rcsb_repository_holdings_combined_entry_container_identifiers": {
                "entry_id": "4HHB",
                "rcsb_id": "4HHB",
                "update_id": UPDATE_ID,
            },
        }
    ).encode("utf-8")
    plan_payload = json.dumps(
        {
            "data": {
                "entries": [
                    {
                        "rcsb_id": "4HHB",
                        "rcsb_accession_info": {
                            "initial_release_date": "1984-07-17T00:00:00Z",
                            "major_revision": 4,
                            "minor_revision": 3,
                        },
                        "exptl": [{"method": "X-RAY DIFFRACTION"}],
                    }
                ]
            }
        }
    ).encode("utf-8")
    full_payload = json.dumps(
        {
            "data": {
                "entries": [
                    {
                        "rcsb_id": "4HHB",
                        "struct": {"title": "HUMAN DEOXYHAEMOGLOBIN"},
                        "exptl": [{"method": "X-RAY DIFFRACTION"}],
                        "refine": [
                            {"ls_R_factor_R_work": 0.17, "ls_R_factor_R_free": 0.21}
                        ],
                        "rcsb_entry_info": {"resolution_combined": [1.74]},
                        "rcsb_accession_info": {
                            "initial_release_date": "1984-07-17T00:00:00Z",
                            "deposit_date": "1984-03-07T00:00:00Z",
                            "revision_date": "2024-02-07T00:00:00Z",
                            "major_revision": 4,
                            "minor_revision": 3,
                            "status_code": "REL",
                        },
                        "polymer_entities": [
                            {
                                "rcsb_polymer_entity_container_identifiers": {
                                    "entity_id": "1",
                                    "asym_ids": ["A"],
                                    "auth_asym_ids": ["A"],
                                    "uniprot_ids": ["P69905"],
                                },
                                "entity_poly": {
                                    "pdbx_seq_one_letter_code_can": "VLSPADKTNVKAAWG",
                                    "rcsb_entity_polymer_type": "Protein",
                                },
                                "rcsb_entity_source_organism": [
                                    {"ncbi_taxonomy_id": 9606}
                                ],
                                "rcsb_cluster_membership": [
                                    {"cluster_id": 42, "identity": 30}
                                ],
                                "polymer_entity_instances": [
                                    {
                                        "rcsb_polymer_entity_instance_container_identifiers": {  # noqa: E501
                                            "asym_id": "A",
                                            "auth_asym_id": "A",
                                        },
                                        "rcsb_polymer_instance_validation_score": [
                                            {"clashscore": 2.5}
                                        ],
                                    }
                                ],
                            }
                        ],
                        "nonpolymer_entities": [
                            {
                                "rcsb_nonpolymer_entity_container_identifiers": {
                                    "entity_id": "3",
                                    "nonpolymer_comp_id": "HEM",
                                },
                                "nonpolymer_comp": {
                                    "chem_comp": {
                                        "id": "HEM",
                                        "name": "HEME",
                                        "formula": "C34 H32 Fe N4 O4",
                                        "formula_weight": 616.5,
                                    },
                                    "rcsb_chem_comp_descriptor": {
                                        "SMILES": "CC1=CC=CC=C1",
                                        "SMILES_stereo": None,
                                        "InChI": None,
                                        "InChIKey": "KABFMIBPWCXCRK-RGGAHWMASA-L",
                                    },
                                },
                                "nonpolymer_entity_instances": [
                                    {
                                        "rcsb_nonpolymer_entity_instance_container_identifiers": {  # noqa: E501
                                            "asym_id": "E",
                                            "auth_asym_id": "A",
                                            "comp_id": "HEM",
                                        },
                                        "rcsb_nonpolymer_instance_validation_score": [
                                            {"RSCC": 0.95, "average_occupancy": 1.0}
                                        ],
                                    }
                                ],
                            }
                        ],
                        "assemblies": [
                            {
                                "rcsb_assembly_container_identifiers": {
                                    "assembly_id": "1"
                                },
                                "pdbx_struct_assembly": {
                                    "oligomeric_count": 4,
                                    "oligomeric_details": "tetrameric",
                                },
                            }
                        ],
                        "rcsb_binding_affinity": [
                            {
                                "comp_id": "HEM",
                                "type": "Kd",
                                "value": 100.0,
                                "unit": "nM",
                                "symbol": "=",
                                "provenance_code": "BindingDB",
                            }
                        ],
                    }
                ]
            }
        }
    ).encode("utf-8")

    transport = _LocalTransport(
        {
            HOLDINGS_PROBE_URL: (200, holdings),
            (GRAPHQL_URL, plan_graphql_body(ids)): (200, plan_payload),
            (GRAPHQL_URL, graphql_body(ids, record_sets=rsets)): (200, full_payload),
        }
    )
    environ = {
        "PROVSNAP_HOME": str(store_path),
        "PROVSNAP_HOST_LOCKS": str(tmp_path / "host-locks"),
    }
    settings = read_settings(environ)
    origins = []
    for host in (SEARCH_HOST, DATA_HOST, VERSIONED_HOST, BCIF_HOST, FILES_HOST):
        origin = origin_from_text(host)
        assert origin is not None
        origins.append(origin)
    parts = RunParts(
        clock=SystemClock(),
        stored=InMemoryStoredTime(),
        politeness=Politeness(),
        source=random.Random(42),  # noqa: S311 - deterministic test RNG
        local=dict.fromkeys(origins, transport),
        platform="linux",
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
    )

    await run_lock(
        recipe_path,
        environ=environ,
        settings=settings,
        parts=parts,
        output=parent_lock,
    )

    # Derive rcsb_complex_table
    complex_lock = tmp_path / "complexes.lock"
    c_res = await derive_run(
        parent_lock,
        transform="rcsb_complex_table",
        output=complex_lock,
        environ=environ,
    )
    assert c_res.verdict == "ok"
    assert (await verify_run(complex_lock, environ=environ)).ok
    c_tbl = await read_table_run(
        complex_lock, "derived.rcsb_complexes", environ=environ
    )
    assert c_tbl.num_rows == 1
    assert c_tbl.column("p_affinity").to_pylist() == [7.0]
    assert c_tbl.column("rscc").to_pylist() == [0.95]
    assert c_tbl.column("is_crystallization_artifact").to_pylist() == [False]

    # Derive rcsb_protein_ml_table and export to Parquet + Croissant
    ml_lock = tmp_path / "protein-ml.lock"
    m_res = await derive_run(
        parent_lock,
        transform="rcsb_protein_ml_table",
        output=ml_lock,
        environ=environ,
    )
    assert m_res.verdict == "ok"
    m_tbl = await read_table_run(ml_lock, "derived.rcsb_protein_ml", environ=environ)
    assert m_tbl.num_rows == 1
    assert m_tbl.column("cluster_id_30").to_pylist() == [42]
    assert m_tbl.column("mean_clashscore").to_pylist() == [2.5]
    assert m_tbl.column("primary_oligomeric_count").to_pylist() == [4]

    export_dir = tmp_path / "export"
    exp = await export_run(ml_lock, export_dir, fmt="parquet", environ=environ)
    assert (export_dir / "derived.rcsb_protein_ml.parquet").exists()
    assert exp.croissant_path is not None
    assert exp.croissant_path.exists()
