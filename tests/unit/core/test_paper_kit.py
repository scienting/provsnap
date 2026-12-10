# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for `provsnap._core.paper_kit` (100% branch coverage)."""

import json
from typing import Any

import pytest
from exact_errors import untyped
from golden import builder as golden_builder

from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.canonical import digest, licensing_id, snapshot_id
from provsnap._core.errors import InternalError
from provsnap._core.lock import Lock
from provsnap._core.paper_kit import (
    PaperOmission,
    render_bibtex,
    render_data_availability,
)
from provsnap._core.reader import read_lock
from provsnap._core.schema import parse_schema


def _schema_sha() -> str:
    return parse_schema(
        {
            "fields": [
                {
                    "name": "_id",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": "key",
                },
                {
                    "name": "_public_on",
                    "type": "date32",
                    "nullable": True,
                    "hashed": True,
                    "role": "date.public",
                    "basis": "test",
                    "bound": "exact",
                    "accession": False,
                },
                {
                    "name": "_public_precision",
                    "type": "string",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
            ]
        }
    ).sha256


def _sample_lock(
    *,
    sources: list[dict[str, Any]] | None = None,
    derived: bool = False,
    reason_codes: list[str] | None = None,
    name: str = "kinase_bench",
) -> Lock:
    schema_sha = _schema_sha()
    if derived:
        parent_id = digest(b"parent-snap")
        content: dict[str, Any] = {
            "name": name,
            "version": "1.0.0",
            "parents": [parent_id],
            "sources": [],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "fixture.items",
                    "tier": "exact",
                    "records": 2,
                    "schema_sha256": schema_sha,
                    "root_sha256": digest(b"derived-root"),
                    "inputs": "listed",
                    "derived_from": [
                        {"kind": "license_map", "digest": digest(b"lic")},
                        {"kind": "record_set", "digest": digest(b"parent-root")},
                    ],
                    "transform": {
                        "id": "provsnap.license_filter",
                        "version": 1,
                        "params": {"licenses": ["CC0-1.0"]},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            ],
        }
        adapters: list[dict[str, Any]] = []
        retrievals: list[dict[str, Any]] = []
    else:
        src_list = sorted(
            sources
            or [
                {
                    "id": "rcsb",
                    "pin": {
                        "kind": "as_of",
                        "as_of": "2026-01-15",
                        "release": "2026-01-15",
                    },
                    "select": {
                        "ids": ["pdb_00001abc"],
                        "missing": [],
                        "window": None,
                        "record_sets": ["entries"],
                        "options": {
                            "files": [],
                            "return_type": "entry",
                            "results_content_type": ["experimental"],
                            "sources": {"exclude": None, "include": None},
                            "filters": None,
                            "similarity": None,
                            "query": None,
                        },
                    },
                }
            ],
            key=lambda item: str(item["id"]),
        )
        record_sets: list[dict[str, Any]] = []
        for src in src_list:
            short = src["select"]["record_sets"][0]
            record_sets.append(
                {
                    "name": f"{src['id']}.{short}",
                    "tier": "dated",
                    "records": 3,
                    "schema_sha256": schema_sha,
                    "root_sha256": digest(f"root-{src['id']}".encode()),
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": f"{src['id']}.normalize",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            )
        record_sets.sort(key=lambda item: str(item["name"]))
        content = {
            "name": name,
            "version": "1.0.0",
            "parents": [],
            "sources": src_list,
            "artifacts": [],
            "record_sets": record_sets,
        }
        adapters = [
            {
                "id": src["id"],
                "distribution": "provsnap",
                "version": "0.1.0",
            }
            for src in src_list
        ]
        retrievals = [
            {
                "source": src["id"],
                "started_at": "2026-12-08T00:00:00Z",
                "finished_at": "2026-12-08T00:00:01Z",
                "upstream_state": None,
            }
            for src in src_list
        ]

    licensing: dict[str, Any] = {
        "registry": {"version": "2026-12-08", "sha256": digest(b"reg")},
        "record_sets": [
            {
                "name": rs["name"],
                "license_root_sha256": digest(f"lic-{rs['name']}".encode()),
                "licenses": {"CC0-1.0": rs["records"]},
            }
            for rs in content["record_sets"]
        ],
        "verdict": {
            "verdict": (
                "ok-with-obligations"
                if reason_codes is not None and len(reason_codes) > 0
                else "ok"
            ),
            "commercial_use": "allowed",
            "share_alike": "not_required",
            "reason_codes": reason_codes or [],
        },
    }
    doc = {
        "lock_version": 1,
        "snapshot_id": snapshot_id(untyped(content)),
        "licensing_id": licensing_id(untyped(licensing)),
        "content": content,
        "licensing": licensing,
        "context": {
            "created_at": "2026-12-08T12:00:00Z",
            "tool": {"name": "provsnap", "version": "0.1.0"},
            "adapters": adapters,
            "environment": {
                "python": "3.14.0",
                "pyarrow": "26.0.0",
                "sqlite": "3.51.0",
                "platform": "linux-64",
            },
            "retrieval_manifest": None,
            "retrievals": retrievals,
        },
    }
    return read_lock(json.dumps(doc).encode("utf-8"))


def test_paper_omission_validation() -> None:
    """Valid `PaperOmission` succeeds; every invalid field raises `InternalError`."""
    ok = PaperOmission(
        record_set="fixture.items",
        license="CC-BY-NC-4.0",
        count=2,
        reason="non_commercial",
    )
    assert ok.count == 2

    bad_cases: list[dict[str, Any]] = [
        {"record_set": "invalid"},
        {"record_set": 1},
        {"license": "not a license!"},
        {"count": 0},
        {"count": True},
        {"reason": ""},
        {"reason": 123},
    ]
    base: dict[str, Any] = {
        "record_set": "fixture.items",
        "license": "CC-BY-NC-4.0",
        "count": 1,
        "reason": "non_commercial",
    }
    for override in bad_cases:
        with pytest.raises(InternalError):
            PaperOmission(**(base | override))


def test_render_bibtex_includes_snapshot_tool_known_and_custom_sources() -> None:
    """Known sources get curated journal entries; custom sources get `@misc`."""
    golden_lock = read_lock(golden_builder.build().lock)
    bib = render_bibtex(golden_lock)
    assert bib.endswith("\n")
    assert (
        f"@misc{{provsnap_{golden_lock.snapshot_id.removeprefix('sha256:')[:12]},"
        in bib
    )
    assert "@software{provsnap," in bib
    assert "@article{berman2000pdb," in bib
    assert "@article{kim2025pubchem," in bib
    assert "@article{zdrazil2024chembl," in bib
    assert render_bibtex(golden_lock) == bib

    custom_lock = _sample_lock(
        name="kinase_bench",
        sources=[
            {
                "id": "custom_vault",
                "pin": {"kind": "rolling", "as_of": None, "release": None},
                "select": {
                    "ids": ["v1"],
                    "missing": [],
                    "window": None,
                    "record_sets": ["items"],
                    "options": {},
                },
            },
        ],
    )
    custom_bib = render_bibtex(custom_lock)
    assert r"Provsnap Snapshot: kinase\_bench" in custom_bib
    assert "@misc{source_custom_vault," in custom_bib
    assert "kind=rolling" in custom_bib


def test_render_bibtex_rejects_non_lock() -> None:
    """Passing a non-`Lock` raises `InternalError`."""
    with pytest.raises(InternalError):
        render_bibtex(untyped("not-a-lock"))


def test_render_data_availability_source_lock_with_omissions_and_reasons() -> None:
    """Source lock Data Availability Statement lists sources, reasons, and omissions."""
    lock = _sample_lock(reason_codes=["attribution_required"])
    omission = PaperOmission(
        record_set="rcsb.entries",
        license="CC-BY-NC-4.0",
        count=4,
        reason="non_commercial",
    )
    das = render_data_availability(
        lock, omissions=[omission], lock_filename="kinase.lock"
    )
    assert das.endswith("\n")
    assert "# Data Availability Statement" in das
    assert lock.snapshot_id in das
    assert lock.licensing_id in das
    assert f"provsnap sync kinase.lock --expect-id {lock.snapshot_id}" in das
    assert "## Pinned Sources" in das
    assert "`rcsb` (kind=as_of, release=2026-01-15, as_of=2026-01-15)" in das
    assert "`attribution_required`" in das
    assert "### Omitted Rows in This Export" in das
    assert "`rcsb.entries`: 4 row(s) under `CC-BY-NC-4.0` (non_commercial)" in das
    assert LEGAL_DISCLAIMER in das


def test_render_data_availability_derived_lock_without_omissions() -> None:
    """Derived lock Data Availability Statement lists parent snapshots."""
    lock = _sample_lock(derived=True)
    das = render_data_availability(lock)
    assert "## Derived Lineage" in das
    assert lock.content.parents[0] in das
    assert "### Omitted Rows in This Export" not in das
    assert "Reason codes:" not in das


def test_render_data_availability_rejects_invalid_arguments() -> None:
    """Non-Lock, empty `lock_filename`, or non-`PaperOmission` raises error."""
    lock = _sample_lock()
    with pytest.raises(InternalError):
        render_data_availability(untyped(123))
    with pytest.raises(InternalError):
        render_data_availability(lock, lock_filename="")
    with pytest.raises(InternalError):
        render_data_availability(lock, omissions=[untyped("bad")])
