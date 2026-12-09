# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the ChEMBL parsers, adapter, and end-to-end lock run."""

import hashlib
import json
import os
import random
import sqlite3
import tarfile
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import pytest

import provsnap.aio
from provsnap._clock import SystemClock
from provsnap._core.adapters import ContentEncoding
from provsnap._core.errors import IntegrityError, InternalError, UpstreamError
from provsnap._core.reader import read_lock
from provsnap._core.recipe import Listed
from provsnap._core.schema import Schema
from provsnap._engine.locking import RunParts, run_lock
from provsnap._engine.settings import Settings
from provsnap._net.hostlock import HostLockFiles
from provsnap._net.limiter import Politeness
from provsnap._net.urls import UrlOrigin
from provsnap._ports import Headers, Request, Response
from provsnap._store.disk import Access
from provsnap._store.sandbox import extract_sqlite_archive, run_sandboxed_query
from provsnap.sources import AdapterContext, Pin
from provsnap.sources.chembl import ChemblAdapter
from provsnap.sources.chembl.adapter import (
    SOURCES_URL,
    STATUS_URL,
    archive_artifact_name,
    archive_url,
    checksums_url,
    chembl_releases,
)
from provsnap.sources.chembl.responses import (
    parse_checksums,
    parse_sources_json,
    parse_status_json,
)
from provsnap.testing import FakeContext, Scenario
from provsnap.testing._context import SqlRunner

STATUS_JSON = json.dumps(
    {
        "chembl_db_version": "ChEMBL_37",
        "chembl_release_date": "2026-05-29",
        "status": "UP",
    }
).encode("utf-8")

SOURCES_JSON = json.dumps(
    {
        "sources": [
            {"src_id": 1, "src_short_name": "LITERATURE"},
            {"src_id": 37, "src_short_name": "BINDINGDB"},
            {"src_id": 38, "src_short_name": "PATENT"},
        ]
    }
).encode("utf-8")


def make_synthetic_chembl_tarball(tmp_path: Path) -> tuple[bytes, str]:
    """Create a tiny valid ChEMBL SQLite `.tar.gz` and return `(bytes, raw_sha256)`."""
    db_path = tmp_path / "chembl_37.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE activities (
                activity_id INTEGER PRIMARY KEY,
                src_id INTEGER,
                year INTEGER,
                pchembl_value REAL,
                molecule_id TEXT
            );
            INSERT INTO activities VALUES
                (10, 1, 2019, 7.2, 'CHEMBL25'),
                (11, 1, 2021, 8.1, 'CHEMBL521'),
                (12, 37, 2020, 6.5, 'CHEMBL120'),
                (13, 1, NULL, 5.9, 'CHEMBL999');
            """
        )
        conn.commit()
    finally:
        conn.close()
    tar_path = tmp_path / "chembl_37_sqlite.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(db_path, arcname="chembl_37/chembl_37_sqlite/chembl_37.db")
    raw = tar_path.read_bytes()
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return raw, digest


def make_sql_runner(tmp_path: Path) -> SqlRunner:
    """Build a `FakeContext` `sql_runner` backed by the real SQLite sandbox."""

    def _run(
        raw_archive: bytes, queries: Sequence[tuple[str, str, Schema]]
    ) -> dict[str, list[dict[str, object]]]:
        stage = tmp_path / "stage"
        stage.mkdir(exist_ok=True)
        tar_file = stage / "release.tar.gz"
        tar_file.write_bytes(raw_archive)
        db = extract_sqlite_archive(tar_file, stage)
        try:
            return {
                name: run_sandboxed_query(db, sql, schema)
                for name, sql, schema in queries
            }
        finally:
            db.unlink(missing_ok=True)
            tar_file.unlink(missing_ok=True)

    return _run


def test_chembl_response_parsers_and_errors() -> None:
    """Status, sources, and checksums parsers handle valid and malformed inputs."""
    status = parse_status_json(STATUS_JSON)
    assert status.release == "37"
    assert status.release_date == "2026-05-29"
    assert status.raw_version == "ChEMBL_37"

    # Day-month-year date format is also supported.
    alt = parse_status_json(
        json.dumps(
            {"chembl_db_version": "ChEMBL_38", "chembl_release_date": "15-01-2027"}
        ).encode()
    )
    assert alt.release == "38"
    assert alt.release_date == "2027-01-15"

    assert parse_sources_json(SOURCES_JSON) == ("1", "37", "38")

    cs = parse_checksums(f"# header\n{'a' * 64}  chembl_37_sqlite.tar.gz\n".encode())
    assert cs == {"chembl_37_sqlite.tar.gz": f"sha256:{'a' * 64}"}

    with pytest.raises(UpstreamError):
        parse_status_json(b"\xff\xfe")
    with pytest.raises(UpstreamError):
        parse_status_json(b"{not json")
    with pytest.raises(UpstreamError):
        parse_status_json(b"[]")
    with pytest.raises(UpstreamError):
        parse_status_json(
            b'{"chembl_db_version": "bad", "chembl_release_date": "2026-05-29"}'
        )
    with pytest.raises(UpstreamError):
        parse_status_json(
            b'{"chembl_db_version": "ChEMBL_37", "chembl_release_date": "bad"}'
        )
    with pytest.raises(UpstreamError):
        parse_sources_json(b'{"sources": "not-a-list"}')
    assert parse_sources_json(b'{"sources": [{"src_id": 0}, {"src_id": "5"}]}') == (
        "0",
        "5",
    )
    with pytest.raises(UpstreamError):
        parse_sources_json(b'{"sources": [{"src_id": -1}]}')
    with pytest.raises(UpstreamError):
        parse_checksums(b"\xff\xfe")
    with pytest.raises(UpstreamError):
        parse_checksums(b"not-a-sha filename.tar.gz\n")


@pytest.mark.anyio
async def test_chembl_adapter_load_listed_and_checksum_mismatch(
    tmp_path: Path,
) -> None:
    """`load_listed` reads `src_id` values; bad digest raises `IntegrityError`."""
    raw_tar, _real_digest = make_synthetic_chembl_tarball(tmp_path)
    wrong_checksums = f"{'0' * 64}  {archive_artifact_name('37')}\n".encode()

    source = Scenario.source_from_recipe(
        ChemblAdapter,
        """\
name = "chembl-unit"
version = "1"

[[source]]
id = "chembl"
release = "37"

[[source.select.query]]
name = "egfr"
sql = "SELECT activity_id, src_id, year, pchembl_value FROM activities"
id_prefix = "chembl.activity"
key = ["activity_id"]
public_year = "year"
source_column = "src_id"
sources = { exclude = [37] }
columns = [
  { name = "activity_id", type = "int", nullable = false },
  { name = "src_id", type = "int" },
  { name = "year", type = "int" },
  { name = "pchembl_value", type = "float64" },
]
""",
        listed=Listed(chembl_src_ids=("1", "37", "38")),
    )
    ctx = FakeContext(
        hosts=ChemblAdapter.hosts,
        answers={
            STATUS_URL: STATUS_JSON,
            SOURCES_URL: SOURCES_JSON,
            checksums_url("37"): wrong_checksums,
            archive_url("37"): raw_tar,
        },
        sql_runner=make_sql_runner(tmp_path),
    )
    adapter = ChemblAdapter()
    listed = await adapter.load_listed(ctx)
    assert listed.chembl_src_ids == ("1", "37", "38")

    resolution = await adapter.resolve(ctx, source)
    assert resolution.releases == chembl_releases("37", "2026-05-29")
    plan = await adapter.plan(
        ctx, source, Pin(kind="release", as_of=None, release="37")
    )
    fetched = await adapter.fetch(ctx, plan)

    async def _drain() -> None:
        async for _ in adapter.normalize(ctx, source, fetched[0]):
            pass

    with pytest.raises(IntegrityError, match=r"checksums\.txt"):
        await _drain()


@pytest.mark.anyio
async def test_chembl_end_to_end_lock_verify_and_read_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end `run_lock`, `verify`, and `read_table` over synthetic ChEMBL."""
    raw_tar, raw_sha256 = make_synthetic_chembl_tarball(tmp_path)
    hex_digest = raw_sha256.removeprefix("sha256:")
    checksums_body = f"{hex_digest}  {archive_artifact_name('37')}\n".encode()

    responses_by_url = {
        STATUS_URL: STATUS_JSON,
        SOURCES_URL: SOURCES_JSON,
        checksums_url("37"): checksums_body,
        archive_url("37"): raw_tar,
    }

    class _Chunks:
        def __init__(self, data: bytes) -> None:
            self._left = [data] if data else []

        def __aiter__(self) -> "_Chunks":
            return self

        async def __anext__(self) -> bytes:
            if not self._left:
                raise StopAsyncIteration
            return self._left.pop(0)

    class _LocalTransport:
        @asynccontextmanager
        async def send(self, request: Request) -> AsyncGenerator[Response]:
            data = responses_by_url.get(request.url)
            status = 200 if data is not None else 404
            payload = b"" if data is None else data
            yield Response(
                status=status,
                headers=Headers([("content-length", str(len(payload)))]),
                content_encoding=ContentEncoding.IDENTITY,
                body=_Chunks(payload),
                attempts_used=1,
                url=request.url,
            )

    store = tmp_path / "store"
    monkeypatch.setenv("PROVSNAP_HOME", str(store))
    recipe = tmp_path / "chembl.toml"
    recipe.write_text(
        """\
name = "chembl-e2e"
version = "1"

[[source]]
id = "chembl"
release = "37"

[source.select.public]
since = 2020-01-01
before = 2023-01-01

[[source.select.query]]
name = "egfr"
sql = "SELECT activity_id, src_id, year, pchembl_value FROM activities"
id_prefix = "chembl.activity"
key = ["activity_id"]
public_year = "year"
source_column = "src_id"
sources = { exclude = [37] }
columns = [
  { name = "activity_id", type = "int", nullable = false },
  { name = "pchembl_value", type = "float64" },
  { name = "src_id", type = "int" },
  { name = "year", type = "int" },
]
""",
        encoding="utf-8",
    )
    lock_path = tmp_path / "chembl.lock"
    local_t = _LocalTransport()
    parts = RunParts(
        clock=SystemClock(),
        stored=HostLockFiles(tmp_path / "host-locks"),
        politeness=Politeness(),
        source=random.Random(7),  # noqa: S311 - fixed deterministic test seed
        local={
            UrlOrigin("www.ebi.ac.uk"): local_t,
            UrlOrigin("ftp.ebi.ac.uk"): local_t,
        },
        platform="linux",
        home=tmp_path,
        access=Access(user=os.geteuid(), shared=False),
    )
    result = await run_lock(
        recipe,
        environ={"PROVSNAP_HOME": str(store)},
        settings=Settings(),
        parts=parts,
        output=lock_path,
    )
    assert result.verdict == "ok-with-obligations"
    assert "share_alike_required" in result.reason_codes

    report = await provsnap.aio.verify(lock_path, expect_id=result.snapshot_id)
    assert report.ok

    table = await provsnap.aio.read_table(result, "chembl.egfr")
    # Row 10 outside, row 11 passes, row 12 excluded by `src_id`, row 13 undated.
    assert table.column("activity_id").to_pylist() == [11]
    assert table.column("_license").to_pylist() == ["CC-BY-SA-3.0"]

    parsed = read_lock(lock_path.read_bytes())
    window = parsed.content.sources[0].select.window
    assert window is not None
    assert window.excluded.undated == 1
    assert window.excluded.imprecise == 0


@pytest.mark.anyio
async def test_chembl_error_branches_and_edge_cases(tmp_path: Path) -> None:
    """Cover malformed parser payloads and defensive adapter error paths."""
    with pytest.raises(UpstreamError, match="chembl_db_version"):
        parse_status_json(b'{"chembl_release_date": "2026-01-01"}')
    with pytest.raises(UpstreamError, match="chembl_release_date"):
        parse_status_json(b'{"chembl_db_version": "ChEMBL_37"}')
    with pytest.raises(UpstreamError, match="unparseable release date"):
        parse_status_json(
            b'{"chembl_db_version": "ChEMBL_37", "chembl_release_date": "32-13-2026"}'
        )

    assert parse_sources_json(b'{"sources": [{"src_id": "5"}]}') == ("5",)
    with pytest.raises(UpstreamError, match="non-object"):
        parse_sources_json(b'{"sources": ["bad"]}')

    with pytest.raises(UpstreamError, match="without a filename"):
        parse_checksums(f"{'a' * 64} *\n".encode())
    assert parse_checksums(
        f"SHA256\tfile\n\n{'a' * 64}\tchembl_35_sqlite.tar.gz\n".encode()
    ) == {"chembl_35_sqlite.tar.gz": f"sha256:{'a' * 64}"}

    source = Scenario.source_from_recipe(
        ChemblAdapter,
        """\
name = "edge"
version = "1"

[[source]]
id = "chembl"
release = "37"

[[source.select.query]]
name = "q"
sql = "SELECT id, tags FROM t"
id_prefix = "chembl.q"
key = ["id"]
columns = [
  { name = "id", type = "int", nullable = false },
  { name = "tags", type = "list<string>", nullable = true },
]
""",
        listed=Listed(chembl_src_ids=("1",)),
    )
    adapter = ChemblAdapter()
    decls = adapter.record_sets_for(source)
    assert "chembl.q" in decls

    ctx_no_sql = FakeContext(
        hosts=ChemblAdapter.hosts,
        answers={checksums_url("37"): f"{'b' * 64}  other.tar.gz\n".encode()},
    )
    with pytest.raises(InternalError, match="numbered release"):
        await adapter.plan(
            ctx_no_sql, source, Pin(kind="rolling", as_of=None, release=None)
        )
    with pytest.raises(UpstreamError, match="does not list"):
        await adapter.plan(
            ctx_no_sql, source, Pin(kind="release", as_of=None, release="37")
        )

    class _NoSqlContext:
        pass

    raw_tar, raw_sha256 = make_synthetic_chembl_tarball(tmp_path)
    ctx_file = FakeContext(
        hosts=ChemblAdapter.hosts,
        answers={
            checksums_url("37"): (
                f"{raw_sha256.removeprefix('sha256:')}  {archive_artifact_name('37')}\n"
            ).encode(),
            archive_url("37"): raw_tar,
        },
    )
    plan = await adapter.plan(
        ctx_file, source, Pin(kind="release", as_of=None, release="37")
    )
    retrieved = (await adapter.fetch(ctx_file, plan))[0]
    with pytest.raises(InternalError, match="query_sqlite"):
        async for _ in adapter.normalize(
            cast("AdapterContext", _NoSqlContext()),
            source,
            retrieved,
        ):
            pass

    class _BadSqlContext:
        async def query_sqlite(
            self, _retrieved: object, _specs: object
        ) -> list[object]:
            return []

    with pytest.raises(InternalError, match="mapping"):
        async for _ in adapter.normalize(
            cast("AdapterContext", _BadSqlContext()),
            source,
            retrieved,
        ):
            pass
