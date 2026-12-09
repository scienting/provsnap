# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Live ChEMBL metadata tests exercising real EMBL-EBI API and checksum endpoints.

These tests verify `load_listed`, `resolve`, and `plan` against the live
EMBL-EBI ChEMBL API and HTTPS archive mirror without downloading the
multi-gigabyte SQLite tarball.
"""

import os
import random
from pathlib import Path

import pytest

from provsnap._clock import SystemClock
from provsnap._core.recipe import Listed
from provsnap._engine.context import RunContext
from provsnap._engine.settings import read_settings
from provsnap._net.client import PoliteClient
from provsnap._net.hostlock import HostLockFiles
from provsnap._net.limiter import Politeness
from provsnap._net.policy import POLICIES
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin
from provsnap._store.disk import Access
from provsnap._store.store import open_run
from provsnap.sources import Pin
from provsnap.sources.chembl import ChemblAdapter
from provsnap.sources.chembl.adapter import archive_artifact_name
from provsnap.testing import Scenario

LIVE_CHEMBL_RECIPE = """\
name = "live-chembl-metadata"
version = "1"

[[source]]
id = "chembl"
release = "35"

[[source.select.query]]
name = "egfr"
sql = "SELECT activity_id FROM activities"
id_prefix = "chembl.activity"
key = ["activity_id"]
columns = [
  { name = "activity_id", type = "int", nullable = false },
]
"""


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_live_chembl_sources_status_and_checksums_plan(
    tmp_path: Path,
) -> None:
    """Verify real ChEMBL `source.json`, `status.json`, and `checksums.txt`."""
    adapter = ChemblAdapter()
    origins = frozenset({UrlOrigin("www.ebi.ac.uk"), UrlOrigin("ftp.ebi.ac.uk")})
    environ = {
        "PROVSNAP_HOME": str(tmp_path / "store"),
        "PROVSNAP_CONTACT": "provsnap-live-test@scienting.org",
    }
    settings = read_settings(environ)
    clock = SystemClock()
    source_rng = random.Random(7)  # noqa: S311 - fixed deterministic test seed
    transport = HttpTransport(
        origins,
        environ=environ,
        policies=POLICIES,
        contact=settings.contact,
        ca_bundle=settings.ca_bundle,
    )
    async with open_run(
        environ,
        platform="linux",
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
        clock=clock,
        source=source_rng,
        notice=lambda _msg: None,
    ) as store:
        client = PoliteClient(
            transport,
            origins=origins,
            policies=POLICIES,
            politeness=Politeness(),
            stored=HostLockFiles(tmp_path / "host-locks"),
            clock=clock,
            source=source_rng,
            sink=store.journal.sink,
            info=transport.info,
            ceilings=dict.fromkeys(origins, 10),
        )
        async with transport, client:
            context = RunContext(
                source=adapter.id,
                hosts=adapter.hosts,
                client=client,
                policies=POLICIES,
                blobs=store.blobs,
                clock=clock,
                max_bytes=adapter.ceilings.max_bytes,
            )
            listed = await adapter.load_listed(context)
            assert listed.chembl_src_ids is not None
            assert "1" in listed.chembl_src_ids
            assert len(listed.chembl_src_ids) >= 20

            source = Scenario.source_from_recipe(
                ChemblAdapter,
                LIVE_CHEMBL_RECIPE,
                listed=Listed(chembl_src_ids=listed.chembl_src_ids),
            )
            resolution = await adapter.resolve(context, source)
            assert resolution.releases is not None
            assert len(resolution.releases) > 0
            latest_release = resolution.releases[-1].release
            assert int(latest_release) >= 35

            plan = await adapter.plan(
                context,
                source,
                Pin(kind="release", as_of=None, release="35"),
            )
            assert len(plan.requests) == 1
            assert plan.requests[0].artifact == archive_artifact_name("35")
            assert plan.requests[0].url.startswith("https://ftp.ebi.ac.uk/")
