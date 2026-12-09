# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Contract suite tests for `ChemblAdapter` via `provsnap.testing.check_adapter`."""

from pathlib import Path

import pytest

from provsnap._core.recipe import Listed
from provsnap.sources.chembl import ChemblAdapter
from provsnap.sources.chembl.adapter import (
    STATUS_URL,
    archive_artifact_name,
    archive_url,
    checksums_url,
    chembl_releases,
)
from provsnap.testing import Scenario, check_adapter
from tests.unit.sources.test_chembl import (
    STATUS_JSON,
    make_sql_runner,
    make_synthetic_chembl_tarball,
)


@pytest.mark.anyio
async def test_chembl_adapter_passes_contract_suite_with_filter_and_window(
    tmp_path: Path,
) -> None:
    """Pinned release with `src_id` source filter and `public_year` window passes."""
    raw_tar, raw_sha256 = make_synthetic_chembl_tarball(tmp_path)
    hex_digest = raw_sha256.removeprefix("sha256:")
    checksums_body = f"{hex_digest}  {archive_artifact_name('37')}\n".encode()

    source = Scenario.source_from_recipe(
        ChemblAdapter,
        """\
name = "chembl-contract"
version = "1"

[[source]]
id = "chembl"
release = "37"

[source.select.public]
since = 2020-01-01
before = 2023-01-01

[[source.select.query]]
name = "egfr_activities"
sql = "SELECT activity_id, src_id, year, pchembl_value, molecule_id FROM activities"
id_prefix = "chembl.activity"
key = ["activity_id"]
public_year = "year"
source_column = "src_id"
sources = { exclude = [37] }
columns = [
  { name = "activity_id", type = "int", nullable = false },
  { name = "molecule_id", type = "string", nullable = false },
  { name = "pchembl_value", type = "float64" },
  { name = "src_id", type = "int" },
  { name = "year", type = "int" },
]
""",
        listed=Listed(chembl_src_ids=("1", "37", "38")),
    )
    scenario = Scenario(
        source=source,
        releases=chembl_releases("37", "2026-05-29"),
        answers={
            STATUS_URL: STATUS_JSON,
            checksums_url("37"): checksums_body,
            archive_url("37"): raw_tar,
        },
        sql_runner=make_sql_runner(tmp_path),
    )
    assert await check_adapter(ChemblAdapter, scenario) == []
