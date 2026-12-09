# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for `provsnap._core.croissant` (100% branch coverage)."""

import json
from typing import Any

import pytest
from exact_errors import untyped

from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    licensing_id,
    snapshot_id,
)
from provsnap._core.croissant import (
    CROISSANT_CONFORMS_TO,
    ENCODING_FORMATS,
    SPDX_URL_PREFIX,
    ExportedFile,
    build_croissant,
    croissant_field_type,
    croissant_to_bytes,
    spdx_license_url,
)
from provsnap._core.errors import InternalError
from provsnap._core.lock import Lock
from provsnap._core.reader import read_lock
from provsnap._core.schema import Schema, parse_schema

EMPTY_HASH = digest(b"")


def _schema(*extra_fields: dict[str, JsonValue]) -> Schema:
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
                *extra_fields,
            ]
        }
    )


def _sample_lock(*, derived: bool = False) -> Lock:
    schema = _schema()
    content: dict[str, Any]
    if derived:
        parent_id = digest(b"parent-content")
        content = {
            "name": "demo-derived",
            "version": "2.0.0",
            "parents": [parent_id],
            "sources": [],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "fixture.items",
                    "tier": "exact",
                    "records": 1,
                    "schema_sha256": schema.sha256,
                    "root_sha256": digest(b"data"),
                    "inputs": "listed",
                    "derived_from": [
                        {"kind": "license_map", "digest": digest(b"lic")},
                        {"kind": "record_set", "digest": digest(b"parent-data")},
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
        adapters: list[JsonValue] = []
        retrievals: list[JsonValue] = []
    else:
        content = {
            "name": "demo",
            "version": "1.0.0",
            "parents": [],
            "sources": [
                {
                    "id": "fixture",
                    "pin": {"kind": "release", "as_of": None, "release": "2026.1"},
                    "select": {
                        "ids": ["a001"],
                        "missing": [],
                        "window": None,
                        "record_sets": ["items"],
                        "options": {},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "fixture.items",
                    "tier": "forward",
                    "records": 1,
                    "schema_sha256": schema.sha256,
                    "root_sha256": digest(b"data"),
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "fixture.normalize",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            ],
        }
        adapters = [{"id": "fixture", "distribution": "provsnap", "version": "0.1.0"}]
        retrievals = [
            {
                "source": "fixture",
                "started_at": "2026-12-08T00:00:00Z",
                "finished_at": "2026-12-08T00:00:01Z",
                "upstream_state": None,
            }
        ]

    licensing: dict[str, Any] = {
        "registry": {"version": "2026-12-08", "sha256": digest(b"reg")},
        "record_sets": [
            {
                "name": "fixture.items",
                "license_root_sha256": digest(b"lic"),
                "licenses": {"CC0-1.0": 1},
            }
        ],
        "verdict": {
            "verdict": "ok",
            "commercial_use": "allowed",
            "share_alike": "not_required",
            "reason_codes": [],
        },
    }
    doc: dict[str, Any] = {
        "lock_version": 1,
        "snapshot_id": snapshot_id(content),
        "licensing_id": licensing_id(licensing),
        "content": content,
        "licensing": licensing,
        "context": {
            "created_at": "2026-12-08T00:00:02Z",
            "tool": {"name": "provsnap", "version": "0.1.0"},
            "adapters": adapters,
            "environment": {
                "python": "3.14.0",
                "pyarrow": "23.0.0",
                "sqlite": "3.51.0",
                "platform": "linux-64",
            },
            "retrieval_manifest": None,
            "retrievals": retrievals,
        },
    }
    return read_lock(json.dumps(doc).encode("utf-8"))


def test_spdx_license_url_maps_standard_and_licenseref() -> None:
    """Standard SPDX IDs get spdx.org URLs; LicenseRef IDs stay verbatim."""
    assert spdx_license_url("CC0-1.0") == f"{SPDX_URL_PREFIX}CC0-1.0"
    assert spdx_license_url("CC-BY-4.0") == f"{SPDX_URL_PREFIX}CC-BY-4.0"
    assert (
        spdx_license_url("LicenseRef-us-government-public-domain")
        == "LicenseRef-us-government-public-domain"
    )
    assert spdx_license_url("licenseref-custom") == "licenseref-custom"
    with pytest.raises(InternalError):
        spdx_license_url("not a license!")


@pytest.mark.parametrize(
    ("type_name", "expected"),
    [
        ("bool", ("sc:Boolean", False)),
        ("int", ("sc:Integer", False)),
        ("float64", ("sc:Float", False)),
        ("string", ("sc:Text", False)),
        ("date32", ("sc:Date", False)),
        ("list<bool>", ("sc:Boolean", True)),
        ("list<int>", ("sc:Integer", True)),
        ("list<float64>", ("sc:Float", True)),
        ("list<string>", ("sc:Text", True)),
        ("list<date32>", ("sc:Date", True)),
    ],
)
def test_croissant_field_type_maps_all_ten_types(
    type_name: str, expected: tuple[str, bool]
) -> None:
    """All ten provsnap schema type names map cleanly to Croissant types."""
    assert croissant_field_type(type_name) == expected


def test_croissant_field_type_rejects_invalid_inputs() -> None:
    """Non-strings, unknown scalars, and unknown list elements fail."""
    with pytest.raises(InternalError):
        croissant_field_type(untyped(42))
    with pytest.raises(InternalError):
        croissant_field_type("decimal128")
    with pytest.raises(InternalError):
        croissant_field_type("list<decimal128>")


def test_exported_file_validation_errors() -> None:
    """Every `ExportedFile` invariant raises `InternalError` when broken."""
    schema = _schema()
    valid_kwargs: dict[str, Any] = {
        "record_set": "fixture.items",
        "filename": "fixture.items.parquet",
        "sha256": digest(b"file"),
        "content_size": 128,
        "schema": schema,
        "rows": 2,
        "licenses": ("CC0-1.0",),
    }
    good = ExportedFile(**valid_kwargs)
    assert good.hex_sha256 == digest(b"file").removeprefix("sha256:")

    bad_cases: list[dict[str, Any]] = [
        {"record_set": "not-a-record-set"},
        {"record_set": 123},
        {"filename": ""},
        {"filename": "sub/file.parquet"},
        {"filename": 123},
        {"sha256": "deadbeef"},
        {"content_size": -1},
        {"content_size": True},
        {"schema": "not-a-schema"},
        {"rows": -1},
        {"rows": False},
        {"licenses": ["CC0-1.0"]},
        {"licenses": ("bad license!",)},
    ]
    for override in bad_cases:
        with pytest.raises(InternalError):
            ExportedFile(**(valid_kwargs | override))


def test_build_croissant_base_lock_parquet_with_all_types() -> None:
    """Build Croissant 1.1 JSON-LD with sorted files, scalar/list fields, and SPDX."""
    lock = _sample_lock(derived=False)
    schema_a = _schema(
        {
            "name": "active",
            "type": "bool",
            "nullable": False,
            "hashed": True,
            "role": None,
        },
        {
            "name": "count",
            "type": "int",
            "nullable": True,
            "hashed": True,
            "role": None,
        },
        {
            "name": "score",
            "type": "float64",
            "nullable": True,
            "hashed": True,
            "role": None,
        },
        {
            "name": "tags",
            "type": "list<string>",
            "nullable": False,
            "hashed": True,
            "role": None,
        },
    )
    schema_b = _schema()
    file_b = ExportedFile(
        record_set="fixture.notes",
        filename="fixture.notes.parquet",
        sha256=digest(b"notes-bytes"),
        content_size=512,
        schema=schema_b,
        rows=1,
        licenses=("LicenseRef-us-government-public-domain", "CC0-1.0"),
    )
    file_a = ExportedFile(
        record_set="fixture.items",
        filename="fixture.items.parquet",
        sha256=digest(b"items-bytes"),
        content_size=1024,
        schema=schema_a,
        rows=2,
        licenses=("CC-BY-4.0", "CC0-1.0"),
    )

    doc = build_croissant(lock, [file_b, file_a], distribution_format="parquet")

    assert doc["@type"] == "sc:Dataset"
    assert doc["conformsTo"] == CROISSANT_CONFORMS_TO
    assert doc["name"] == "demo"
    assert doc["version"] == "1.0.0"
    assert doc["identifier"] == lock.snapshot_id
    assert doc["isLiveDataset"] is False
    assert LEGAL_DISCLAIMER in str(doc["description"])
    assert "prov:wasDerivedFrom" not in doc
    assert doc["license"] == [
        "LicenseRef-us-government-public-domain",
        f"{SPDX_URL_PREFIX}CC-BY-4.0",
        f"{SPDX_URL_PREFIX}CC0-1.0",
    ]

    distribution = untyped(doc["distribution"])
    assert [item["@id"] for item in distribution] == [
        "file/fixture.items",
        "file/fixture.notes",
    ]
    assert distribution[0]["encodingFormat"] == ENCODING_FORMATS["parquet"]
    assert distribution[0]["contentUrl"] == "fixture.items.parquet"
    assert distribution[0]["sha256"] == file_a.hex_sha256
    assert distribution[0]["contentSize"] == "1024 B"

    record_sets = untyped(doc["recordSet"])
    assert [rs["@id"] for rs in record_sets] == ["fixture.items", "fixture.notes"]
    assert record_sets[0]["key"] == {"@id": "fixture.items/_id"}
    fields_by_name = {f["name"]: f for f in record_sets[0]["field"]}
    assert fields_by_name["_id"]["dataType"] == "sc:Text"
    assert fields_by_name["_public_on"]["dataType"] == "sc:Date"
    assert fields_by_name["active"]["dataType"] == "sc:Boolean"
    assert fields_by_name["count"]["dataType"] == "sc:Integer"
    assert fields_by_name["score"]["dataType"] == "sc:Float"
    assert fields_by_name["tags"]["dataType"] == "sc:Text"
    assert fields_by_name["tags"]["repeated"] is True
    assert "repeated" not in fields_by_name["_id"]
    assert fields_by_name["tags"]["source"] == {
        "fileObject": {"@id": "file/fixture.items"},
        "extract": {"column": "tags"},
    }

    raw = croissant_to_bytes(doc)
    assert raw.endswith(b"\n")
    assert raw[:-1] == canonical_json(doc)
    assert json.loads(raw) == doc


def test_build_croissant_derived_lock_csv_includes_was_derived_from() -> None:
    """Derived locks emit `prov:wasDerivedFrom` and CSV uses `text/csv`."""
    lock = _sample_lock(derived=True)
    exported = ExportedFile(
        record_set="fixture.items",
        filename="fixture.items.csv",
        sha256=digest(b"csv-bytes"),
        content_size=64,
        schema=_schema(),
        rows=1,
        licenses=("CC0-1.0",),
    )
    doc = build_croissant(lock, [exported], distribution_format="csv")
    assert doc["prov:wasDerivedFrom"] == list(lock.content.parents)
    distribution = untyped(doc["distribution"])
    assert distribution[0]["encodingFormat"] == "text/csv"


def test_build_croissant_and_serialize_reject_invalid_arguments() -> None:
    """Invalid lock, format, file item, duplicate record set, or document fails."""
    lock = _sample_lock(derived=False)
    exported = ExportedFile(
        record_set="fixture.items",
        filename="fixture.items.parquet",
        sha256=digest(b"x"),
        content_size=10,
        schema=_schema(),
        rows=0,
    )
    with pytest.raises(InternalError):
        build_croissant(
            untyped("not-a-lock"), [exported], distribution_format="parquet"
        )
    with pytest.raises(InternalError):
        build_croissant(lock, [exported], distribution_format="tsv")
    with pytest.raises(InternalError):
        build_croissant(lock, [untyped("bad")], distribution_format="parquet")
    with pytest.raises(InternalError):
        build_croissant(lock, [exported, exported], distribution_format="parquet")
    with pytest.raises(InternalError):
        croissant_to_bytes(untyped(["not-a-mapping"]))
