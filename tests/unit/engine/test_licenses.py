# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `provsnap licenses` (`licenses_run`, `provsnap.licenses`, and CLI)."""

from pathlib import Path

import pytest

import provsnap
import provsnap.aio
from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.errors import InputFileRefusedError, LockStructureError
from provsnap._engine.licenses import LicenseReport, licenses_run
from provsnap.cli.commands import licenses_data, licenses_lines

FIXTURE_RECIPE = """\
name = "licenses-test"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids = ["a001", "a002"]
"""


def _lock_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    provsnap.lock(recipe, output=lock_path)
    return lock_path


@pytest.mark.anyio
async def test_licenses_run_reads_lock_without_touching_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`licenses_run` succeeds even when `PROVSNAP_HOME` is an empty directory."""
    lock_path = _lock_fixture(tmp_path, monkeypatch)
    empty_store = tmp_path / "empty-store"
    empty_store.mkdir()
    monkeypatch.setenv("PROVSNAP_HOME", str(empty_store))

    report = await licenses_run(lock_path)
    assert isinstance(report, LicenseReport)
    assert report.verdict == "ok"
    assert report.commercial_use == "allowed"
    assert report.share_alike == "not_required"
    assert report.reason_codes == ()
    assert report.disclaimer == LEGAL_DISCLAIMER
    assert [rs.name for rs in report.record_sets] == ["fixture.items", "fixture.notes"]
    assert report.record_sets[0].records == 2
    assert dict(report.record_sets[0].counts) == {"CC0-1.0": 2}
    assert list(empty_store.iterdir()) == []


@pytest.mark.anyio
async def test_licenses_sync_and_async_accept_path_and_lock_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both `provsnap.licenses` and `provsnap.aio.licenses` return matching reports."""
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    recipe = tmp_path / "recipe.toml"
    recipe.write_text(FIXTURE_RECIPE, encoding="utf-8")
    lock_path = tmp_path / "snapshot.lock"
    locked = provsnap.lock(recipe, output=lock_path)

    sync_report = provsnap.licenses(locked)
    async_report = await provsnap.aio.licenses(lock_path)
    assert sync_report == async_report
    assert sync_report.snapshot_id == locked.snapshot_id


def test_licenses_formatters_include_reason_codes_empty_rs_and_disclaimer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text and JSON formatters render reason codes, empty sets, and disclaimer."""
    lock_path = _lock_fixture(tmp_path, monkeypatch)
    report = provsnap.licenses(lock_path)
    lines = licenses_lines(report)
    data = licenses_data(report)
    assert any(line == "verdict ok" for line in lines)
    assert any(
        line.startswith("record_set fixture.items 2 (CC0-1.0=2)") for line in lines
    )
    assert any(line == f"disclaimer {LEGAL_DISCLAIMER}" for line in lines)
    assert isinstance(data, dict)
    assert data["verdict"] == "ok"
    assert data["disclaimer"] == LEGAL_DISCLAIMER

    # Synthetic report with reason codes and an empty record set covers both paths.
    blocked = LicenseReport(
        snapshot_id=report.snapshot_id,
        licensing_id=report.licensing_id,
        registry_version=report.registry_version,
        registry_sha256=report.registry_sha256,
        verdict="blocked",
        commercial_use="unknown",
        share_alike="unknown",
        reason_codes=("unverified",),
        record_sets=(
            type(report.record_sets[0])(
                name="fixture.items",
                records=0,
                license_root_sha256=report.record_sets[0].license_root_sha256,
                counts={},
            ),
        ),
        disclaimer=LEGAL_DISCLAIMER,
    )
    blocked_lines = licenses_lines(blocked)
    assert "verdict blocked (unverified)" in blocked_lines
    assert "record_set fixture.items 0 (empty)" in blocked_lines


def test_licenses_rejects_missing_or_corrupt_lockfile(tmp_path: Path) -> None:
    """Missing or malformed lockfiles raise typed errors."""
    with pytest.raises(InputFileRefusedError):
        provsnap.licenses(tmp_path / "missing.lock")
    bad = tmp_path / "bad.lock"
    bad.write_text('{"schema_version": 1}', encoding="utf-8")
    with pytest.raises(LockStructureError):
        provsnap.licenses(bad)
