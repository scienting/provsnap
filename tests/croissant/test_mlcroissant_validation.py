# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Offline validation of `provsnap export` Croissant 1.1 JSON-LD with `mlcroissant`."""

import importlib
import json
from pathlib import Path
from typing import Protocol, cast

import pytest

import provsnap


class _CroissantIssues(Protocol):
    errors: set[object]
    warnings: set[object]


class _CroissantContext(Protocol):
    issues: _CroissantIssues


class _CroissantMetadata(Protocol):
    ctx: _CroissantContext


class _CroissantDataset(Protocol):
    metadata: _CroissantMetadata

    def records(self, *, record_set: str) -> list[dict[str, object]]: ...


class _MlCroissantModule(Protocol):
    def Dataset(self, *, jsonld: str) -> _CroissantDataset: ...  # noqa: N802


# Third-party deprecation warnings emitted inside `rdflib` and `mlcroissant`
# when validating JSON-LD and reading Parquet tables under pandas 3.
pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:ConjunctiveGraph is deprecated:DeprecationWarning:rdflib"
    ),
    pytest.mark.filterwarnings(
        "ignore:The inplace keyword in DataFrame.reset_index is deprecated:"
        "Warning:mlcroissant"
    ),
]

FIXTURE_RECIPE = """\
name = "croissant-check"
version = "1.0.0"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items", "notes"]
"""


def _load_mlcroissant() -> _MlCroissantModule:
    return cast("_MlCroissantModule", importlib.import_module("mlcroissant"))


def _validate_croissant_dir(
    export_dir: Path, *, allow_warnings: bool = False
) -> _CroissantDataset:
    mlc = _load_mlcroissant()
    croissant_path = export_dir / "croissant.json"
    assert croissant_path.is_file()
    dataset = mlc.Dataset(jsonld=str(croissant_path))
    issues = dataset.metadata.ctx.issues
    assert not issues.errors, f"Croissant errors: {issues.errors}"
    if not allow_warnings:
        assert not issues.warnings, f"Croissant warnings: {issues.warnings}"
    return dataset


@pytest.mark.parametrize("fmt", ["parquet", "csv"])
def test_exported_snapshot_validates_with_mlcroissant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    """Complete Parquet and CSV exports validate cleanly and stream records."""
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))

    recipe = tmp_path / "dataset.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    provsnap.lock(recipe, output=lock_path)

    out_dir = tmp_path / f"export-{fmt}"
    export_fmt = "parquet" if fmt == "parquet" else "csv"
    result = provsnap.export(
        lock_path,
        out_dir,
        fmt=export_fmt,
        allow_noncommercial=True,
        croissant=True,
        paper_kit=True,
    )
    assert result.croissant_path == out_dir / "croissant.json"
    assert result.references_path == out_dir / "references.bib"
    assert result.data_availability_path == out_dir / "data_availability.md"

    dataset = _validate_croissant_dir(out_dir)
    records = list(dataset.records(record_set="fixture.items"))
    assert len(records) == 2


def test_derived_snapshot_with_was_derived_from_validates_with_mlcroissant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Derived locks carrying `prov:wasDerivedFrom` validate with zero issues."""
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))

    recipe = tmp_path / "dataset.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    parent_lock = tmp_path / "parent.lock"
    parent = provsnap.lock(recipe, output=parent_lock)

    derived_lock = tmp_path / "derived.lock"
    provsnap.derive(
        parent_lock,
        transform="license_filter",
        output=derived_lock,
        record_set="fixture.items",
        params={"allowed_licenses": ["CC0-1.0"]},
    )

    out_dir = tmp_path / "export-derived"
    provsnap.export(derived_lock, out_dir, fmt="parquet", croissant=True)

    raw_doc = json.loads((out_dir / "croissant.json").read_text(encoding="utf-8"))
    assert raw_doc["prov:wasDerivedFrom"] == [parent.snapshot_id]

    dataset = _validate_croissant_dir(out_dir)
    records = list(dataset.records(record_set="fixture.items"))
    assert len(records) >= 1


def test_empty_exported_record_set_validates_with_mlcroissant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A derived lock filtering to zero rows still validates with `mlcroissant`."""
    store = tmp_path / "store"
    host_locks = tmp_path / "host-locks"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    monkeypatch.setenv("PROVSNAP_HOST_LOCKS", str(host_locks))

    recipe = tmp_path / "dataset.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    parent_lock = tmp_path / "parent.lock"
    provsnap.lock(recipe, output=parent_lock)

    empty_lock = tmp_path / "empty.lock"
    provsnap.derive(
        parent_lock,
        transform="license_filter",
        output=empty_lock,
        record_set="fixture.items",
        params={"allowed_licenses": ["MIT"]},
    )

    out_dir = tmp_path / "export-empty"
    provsnap.export(empty_lock, out_dir, fmt="csv", croissant=True)

    dataset = _validate_croissant_dir(out_dir, allow_warnings=True)
    records = list(dataset.records(record_set="fixture.items"))
    assert records == []
