# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the built-in Hugging Face Hub adapter and parsers (ADR 0097)."""

import datetime as dt
import gzip
import hashlib
import json

import pytest

from provsnap._core.errors import IntegrityError, InternalError, UpstreamError
from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.selection import Pin
from provsnap.sources import ContentEncoding, PlannedRequest, ResponseClass, Retrieved
from provsnap.sources.huggingface import FILES, REPOSITORIES, HuggingfaceAdapter
from provsnap.sources.huggingface.adapter import (
    HOSTS,
    commits_url,
    file_record_id,
    parse_repo_id,
    repo_record_id,
    resolve_url,
    revision_url,
    tree_url,
)
from provsnap.sources.huggingface.responses import (
    SPDX_LICENSE_MAP,
    normalize_hf_license,
    parse_commits,
    parse_repo_metadata,
    parse_tree,
)
from provsnap.testing import Scenario
from provsnap.testing._context import FakeContext

SHA_NEW = "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d"
SHA_OLD_SAME_DAY = "fca6366ef8bb9931c2284f475fec7d5cd270c6df"
SHA_EARLIER = "1111111111111111111111111111111111111111"
SHA_ANCIENT = "2222222222222222222222222222222222222222"


def _jbytes(obj: object) -> bytes:
    return json.dumps(obj).encode("utf-8")


# License Normalization and Parsers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("apache-2.0", "Apache-2.0"),
        ("  Apache-2.0  ", "Apache-2.0"),
        ("bsd-3-clause", "BSD-3-Clause"),
        ("cc-by-4.0", "CC-BY-4.0"),
        ("cc-by-nc-4.0", "CC-BY-NC-4.0"),
        ("cc-by-nc-nd-4.0", "CC-BY-NC-ND-4.0"),
        ("cc-by-sa-4.0", "CC-BY-SA-4.0"),
        ("cc0-1.0", "CC0-1.0"),
        ("MIT", "MIT"),
        ("mit", "MIT"),
        ("other", None),
        ("llama3.1", None),
        ("", None),
    ],
)
def test_normalize_hf_license(raw: str, expected: str | None) -> None:
    """Known HF tags map to canonical SPDX IDs; unknown tags yield `None`."""
    assert normalize_hf_license(raw) == expected
    assert len(SPDX_LICENSE_MAP) == 8


def test_parse_commits_valid_and_leap_second() -> None:
    """Valid commit listings parse SHA, UTC date, and original timestamp."""
    raw = _jbytes(
        [
            {"id": SHA_NEW, "date": "2022-06-20T14:17:01.000Z"},
            {"id": SHA_OLD_SAME_DAY, "date": "2022-06-20T23:59:60+00:00"},
            {"id": SHA_EARLIER, "date": "2022-06-19T23:30:00-02:00"},
        ]
    )
    commits = parse_commits(raw)
    assert len(commits) == 3
    assert commits[0].sha == SHA_NEW
    assert commits[0].date == "2022-06-20"
    assert commits[1].date == "2022-06-20"
    # 23:30 -02:00 is 01:30 UTC the next day.
    assert commits[2].date == "2022-06-20"


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff\xfe",
        b"{invalid",
        b'{"id": "x"}',
        b'[{"id": "x", "id": "y"}]',
        b'[{"id": NaN}]',
        _jbytes(["not-an-object"]),
        _jbytes([{"id": "short", "date": "2022-06-20T00:00:00Z"}]),
        _jbytes([{"id": SHA_NEW, "date": "not-a-timestamp"}]),
        _jbytes([{"id": SHA_NEW, "date": "2022-06-20T12:00:00"}]),
        _jbytes([{"id": SHA_NEW, "date": 123}]),
        _jbytes([{"id": "", "date": "2022-06-20T00:00:00Z"}]),
    ],
)
def test_parse_commits_rejects_malformed_payloads(payload: bytes) -> None:
    """Malformed commit responses raise `UpstreamError`."""
    with pytest.raises(UpstreamError):
        parse_commits(payload)


def test_parse_commits_rejects_deep_nesting() -> None:
    """Excessive JSON nesting raises `UpstreamError`."""
    deep = ("[" * 40 + "]" * 40).encode("utf-8")
    with pytest.raises(UpstreamError):
        parse_commits(deep)


def test_parse_repo_metadata_single_multi_tags_and_gated() -> None:
    """Repo metadata handles `cardData` string/list, tags fallback, and gated."""
    # Single `cardData` string license -> canonical `license_key`.
    meta = parse_repo_metadata(
        _jbytes(
            {
                "id": "scikit-learn/iris",
                "sha": SHA_NEW,
                "createdAt": "2022-06-20T14:10:10.000Z",
                "lastModified": "2022-06-20T14:17:01.000Z",
                "gated": False,
                "cardData": {"license": "cc0-1.0"},
                "tags": ["license:cc0-1.0"],
            }
        ),
        repo_type="dataset",
    )
    assert meta.repo_id == "dataset:scikit-learn/iris"
    assert meta.repo_type == "dataset"
    assert meta.sha == SHA_NEW
    assert meta.created_at == dt.date(2022, 6, 20)
    assert meta.last_modified == dt.date(2022, 6, 20)
    assert meta.card_licenses == ("cc0-1.0",)
    assert meta.license_key == "CC0-1.0"
    assert meta.gated is False

    # Dual license list -> conservative None license_key.
    dual = parse_repo_metadata(
        _jbytes(
            {
                "id": "org/dual",
                "sha": SHA_NEW,
                "gated": "auto",
                "cardData": {"license": ["mit", "apache-2.0"]},
            }
        ),
        repo_type="model",
    )
    assert dual.card_licenses == ("apache-2.0", "mit")
    assert dual.license_key is None
    assert dual.gated is True
    assert dual.created_at is None
    assert dual.last_modified is None

    # Fallback to `tags` when `cardData` lacks license; manual gated.
    from_tags = parse_repo_metadata(
        _jbytes(
            {
                "id": "org/tagged",
                "sha": SHA_NEW,
                "gated": "manual",
                "tags": ["pytorch", "license:apache-2.0"],
            }
        ),
        repo_type="model",
    )
    assert from_tags.card_licenses == ("apache-2.0",)
    assert from_tags.license_key == "Apache-2.0"
    assert from_tags.gated is True

    # No license anywhere -> empty card_licenses and None license_key.
    unlicensed = parse_repo_metadata(
        _jbytes({"id": "org/none", "sha": SHA_NEW}),
        repo_type="model",
    )
    assert unlicensed.card_licenses == ()
    assert unlicensed.license_key is None
    assert unlicensed.gated is False


@pytest.mark.parametrize(
    ("repo_type", "payload"),
    [
        ("space", _jbytes({"id": "a/b", "sha": SHA_NEW})),
        ("dataset", _jbytes(["not-object"])),
        ("dataset", _jbytes({"id": "noslash", "sha": SHA_NEW})),
        ("dataset", _jbytes({"id": "/leading", "sha": SHA_NEW})),
        ("dataset", _jbytes({"id": "a/b", "sha": "bad"})),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "createdAt": "bad"})),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "gated": "weird"})),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "gated": 1})),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "cardData": "bad"})),
        (
            "dataset",
            _jbytes({"id": "a/b", "sha": SHA_NEW, "cardData": {"license": 123}}),
        ),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "tags": "not-list"})),
        ("dataset", _jbytes({"id": "a/b", "sha": SHA_NEW, "tags": [123]})),
    ],
)
def test_parse_repo_metadata_rejects_invalid(repo_type: str, payload: bytes) -> None:
    """Malformed repository metadata raises `UpstreamError`."""
    with pytest.raises(UpstreamError):
        parse_repo_metadata(payload, repo_type=repo_type)


def test_parse_tree_sorts_files_skips_directories_and_parses_lfs() -> None:
    """Tree parser skips directories, sorts files by path, and validates LFS."""
    lfs_hash = "a" * 64
    raw = _jbytes(
        [
            {"type": "directory", "path": "data", "oid": "1" * 40, "size": 0},
            {
                "type": "file",
                "path": "weights/model.safetensors",
                "oid": "2" * 40,
                "size": 1024,
                "lfs": {"oid": lfs_hash, "size": 1024, "pointerSize": 131},
            },
            {
                "type": "file",
                "path": "README.md",
                "oid": "3" * 40,
                "size": 42,
            },
        ]
    )
    files = parse_tree(raw)
    assert [f.path for f in files] == ["README.md", "weights/model.safetensors"]
    assert files[0].lfs_sha256 is None
    assert files[0].lfs_size is None
    assert files[1].lfs_sha256 == lfs_hash
    assert files[1].lfs_size == 1024


@pytest.mark.parametrize(
    "payload",
    [
        _jbytes({"not": "a list"}),
        _jbytes([{"type": "symlink", "path": "a", "oid": "1" * 40, "size": 1}]),
        _jbytes([{"type": "file", "path": "/abs", "oid": "1" * 40, "size": 1}]),
        _jbytes([{"type": "file", "path": "a/../b", "oid": "1" * 40, "size": 1}]),
        _jbytes([{"type": "file", "path": "a\\b", "oid": "1" * 40, "size": 1}]),
        _jbytes([{"type": "file", "path": "a\x00b", "oid": "1" * 40, "size": 1}]),
        _jbytes(
            [
                {"type": "file", "path": "dup.txt", "oid": "1" * 40, "size": 1},
                {"type": "file", "path": "dup.txt", "oid": "2" * 40, "size": 2},
            ]
        ),
        _jbytes([{"type": "file", "path": "a", "oid": "bad-oid", "size": 1}]),
        _jbytes([{"type": "file", "path": "a", "oid": "1" * 40, "size": -1}]),
        _jbytes([{"type": "file", "path": "a", "oid": "1" * 40, "size": True}]),
        _jbytes(
            [
                {
                    "type": "file",
                    "path": "a",
                    "oid": "1" * 40,
                    "size": 1,
                    "lfs": {"oid": "short", "size": 1},
                }
            ]
        ),
        _jbytes(
            [
                {
                    "type": "file",
                    "path": "a",
                    "oid": "1" * 40,
                    "size": 1,
                    "lfs": {"oid": "a" * 64, "size": -5},
                }
            ]
        ),
    ],
)
def test_parse_tree_rejects_invalid(payload: bytes) -> None:
    """Malformed tree responses raise `UpstreamError`."""
    with pytest.raises(UpstreamError):
        parse_tree(payload)


# URL and ID Helpers


def test_url_and_record_id_helpers() -> None:
    """Helper builders produce canonical URLs and percent-encoded `_id` values."""
    assert parse_repo_id("dataset:scikit-learn/iris") == (
        "dataset",
        "scikit-learn",
        "iris",
    )
    with pytest.raises(InternalError):
        parse_repo_id("bad-id")

    assert (
        commits_url("dataset", "scikit-learn", "iris")
        == "https://huggingface.co/api/datasets/scikit-learn/iris/commits/main"
    )
    assert (
        revision_url("model", "org", "m", SHA_NEW)
        == f"https://huggingface.co/api/models/org/m/revision/{SHA_NEW}"
    )
    assert (
        tree_url("dataset", "org", "d", SHA_NEW)
        == f"https://huggingface.co/api/datasets/org/d/tree/{SHA_NEW}?recursive=true"
    )
    assert (
        resolve_url("dataset", "org", "d", SHA_NEW, "sub/my file.csv")
        == f"https://huggingface.co/datasets/org/d/resolve/{SHA_NEW}/sub/my%20file.csv"
    )
    assert (
        resolve_url("model", "org", "m", SHA_NEW, "config.json")
        == f"https://huggingface.co/org/m/resolve/{SHA_NEW}/config.json"
    )
    assert repo_record_id("dataset:org/d") == "hf.repo:dataset:org/d"
    assert (
        file_record_id("dataset:org/d", "dir/my file #1.csv")
        == "hf.file:dataset:org/d:dir/my%20file%20%231.csv"
    )
    with pytest.raises(UpstreamError):
        file_record_id("dataset:org/d", "a" * 300)


# Adapter Resolution, Planning, and Normalization


def _source(recipe: str) -> NormalizedSource:
    return Scenario.source_from_recipe(HuggingfaceAdapter, recipe)


@pytest.mark.anyio
async def test_single_repo_as_of_breaks_same_day_tie_by_timestamp() -> None:
    """`as_of` keeps only the newest commit on each UTC calendar date."""
    recipe = """\
name = "hf-tie"
version = "1"

[[source]]
id = "huggingface"
as_of = 2022-06-20

[source.select]
ids = ["dataset:scikit-learn/iris"]
"""
    source = _source(recipe)
    # SHA_OLD_SAME_DAY sorts AFTER SHA_NEW in byte order (`fca6...` > `0bda...`),
    # but SHA_NEW has the later timestamp on 2022-06-20.
    commits_payload = _jbytes(
        [
            {"id": SHA_NEW, "date": "2022-06-20T14:17:01.000Z"},
            {"id": SHA_OLD_SAME_DAY, "date": "2022-06-20T14:10:39.000Z"},
            {"id": SHA_EARLIER, "date": "2022-06-15T10:00:00.000Z"},
        ]
    )
    ctx = FakeContext(
        hosts=HOSTS,
        answers={commits_url("dataset", "scikit-learn", "iris"): commits_payload},
    )
    adapter = HuggingfaceAdapter()
    resolution = await adapter.resolve(ctx, source)
    assert resolution.releases == (
        Release(release=SHA_EARLIER, date="2022-06-15"),
        Release(release=SHA_NEW, date="2022-06-20"),
    )
    assert resolution.upstream_state == SHA_NEW


@pytest.mark.anyio
async def test_single_repo_release_probes_older_sha_outside_first_page() -> None:
    """Exact SHA pin probes `/revision/<sha>` when absent from `/commits/main`."""
    recipe = f"""\
name = "hf-old-sha"
version = "1"

[[source]]
id = "huggingface"
release = "{SHA_ANCIENT}"

[source.select]
ids = ["model:org/demo"]
"""
    source = _source(recipe)
    ctx = FakeContext(
        hosts=HOSTS,
        answers={
            commits_url("model", "org", "demo"): _jbytes(
                [{"id": SHA_NEW, "date": "2025-01-10T00:00:00Z"}]
            ),
            revision_url("model", "org", "demo", SHA_ANCIENT): _jbytes(
                {
                    "id": "org/demo",
                    "sha": SHA_ANCIENT,
                    "createdAt": "2020-01-01T00:00:00Z",
                    "lastModified": "2021-05-05T00:00:00Z",
                    "gated": False,
                }
            ),
        },
    )
    adapter = HuggingfaceAdapter()
    resolution = await adapter.resolve(ctx, source)
    assert resolution.releases == (
        Release(release=SHA_NEW, date="2025-01-10"),
        Release(release=SHA_ANCIENT, date="2021-05-05"),
    )
    assert resolution.upstream_state == SHA_NEW


@pytest.mark.anyio
async def test_single_repo_rolling_and_missing_repo() -> None:
    """Rolling single repo returns `releases=None` and plans missing 404 cleanly."""
    recipe = """\
name = "hf-rolling"
version = "1"

[[source]]
id = "huggingface"

[source.select]
ids = ["dataset:org/missing"]
"""
    source = _source(recipe)
    ctx = FakeContext(hosts=HOSTS, answers={})
    adapter = HuggingfaceAdapter()
    resolution = await adapter.resolve(ctx, source)
    assert resolution.releases is None
    assert resolution.upstream_state is None
    plan = await adapter.plan(
        ctx, source, Pin(kind="rolling", as_of=None, release=None)
    )
    assert plan.requests == ()
    assert dict(plan.missing) == {"dataset:org/missing": "not_found"}


@pytest.mark.anyio
async def test_multi_repo_as_of_handles_after_pin_and_not_found() -> None:
    """Multi-repo `as_of` pins each repo independently and accounts missing ones."""
    recipe = """\
name = "hf-multi"
version = "1"

[[source]]
id = "huggingface"
as_of = 2024-05-01

[source.select]
ids = ["dataset:org/a", "model:org/future", "model:org/gone"]
record_sets = ["repositories"]
"""
    source = _source(recipe)
    answers = {
        commits_url("dataset", "org", "a"): _jbytes(
            [
                {"id": SHA_NEW, "date": "2024-06-01T00:00:00Z"},
                {"id": SHA_EARLIER, "date": "2024-04-20T12:00:00Z"},
            ]
        ),
        commits_url("model", "org", "future"): _jbytes(
            [{"id": SHA_OLD_SAME_DAY, "date": "2024-06-01T00:00:00Z"}]
        ),
        revision_url("dataset", "org", "a", SHA_EARLIER): _jbytes(
            {
                "id": "org/a",
                "sha": SHA_EARLIER,
                "createdAt": "2024-01-01T00:00:00Z",
                "lastModified": "2024-04-20T12:00:00Z",
                "gated": False,
                "cardData": {"license": "mit"},
            }
        ),
        tree_url("dataset", "org", "a", SHA_EARLIER): _jbytes([]),
    }
    ctx = FakeContext(hosts=HOSTS, answers=answers)
    adapter = HuggingfaceAdapter()
    resolution = await adapter.resolve(ctx, source)
    assert resolution.releases == (
        Release(release="2024-04-20", date="2024-04-20"),
        Release(release="2024-06-01", date="2024-06-01"),
    )
    pin = Pin(kind="as_of", as_of="2024-05-01", release="2024-04-20")
    plan = await adapter.plan(ctx, source, pin)
    assert len(plan.requests) == 1
    assert plan.requests[0].url == revision_url("dataset", "org", "a", SHA_EARLIER)
    assert dict(plan.missing) == {
        "model:org/future": "after_pin",
        "model:org/gone": "not_found",
    }


@pytest.mark.anyio
async def test_multi_repo_rolling_and_release_behavior() -> None:
    """Multi-repo rolling returns `releases=None`; multi-repo release returns `()`."""
    rolling_source = _source(
        """\
name = "hf-multi-rolling"
version = "1"

[[source]]
id = "huggingface"

[source.select]
ids = ["dataset:org/a", "model:org/b"]
"""
    )
    ctx = FakeContext(hosts=HOSTS, answers={})
    adapter = HuggingfaceAdapter()
    res = await adapter.resolve(ctx, rolling_source)
    assert res.releases is None

    release_source = _source(
        f"""\
name = "hf-multi-rel"
version = "1"

[[source]]
id = "huggingface"
release = "{SHA_NEW}"

[source.select]
ids = ["dataset:org/a", "model:org/b"]
"""
    )
    res_rel = await adapter.resolve(ctx, release_source)
    assert res_rel.releases == ()


@pytest.mark.anyio
async def test_lfs_sha256_verification_match_and_mismatch_including_gzip() -> None:
    """LFS files verify raw SHA-256 against `lfs.oid` and reject drift."""
    recipe = f"""\
name = "hf-lfs"
version = "1"

[[source]]
id = "huggingface"
release = "{SHA_NEW}"

[source.select]
ids = ["model:org/weights"]
record_sets = ["files"]
"""
    source = _source(recipe)
    plain = b'{"a":1}\n'
    gz_bytes = gzip.compress(plain)
    gz_sha = hashlib.sha256(gz_bytes).hexdigest()
    good_answers = {
        commits_url("model", "org", "weights"): _jbytes(
            [{"id": SHA_NEW, "date": "2025-02-01T00:00:00Z"}]
        ),
        revision_url("model", "org", "weights", SHA_NEW): _jbytes(
            {
                "id": "org/weights",
                "sha": SHA_NEW,
                "createdAt": "2025-01-01T00:00:00Z",
                "lastModified": "2025-02-01T00:00:00Z",
                "gated": False,
                "cardData": {"license": "apache-2.0"},
            }
        ),
        tree_url("model", "org", "weights", SHA_NEW): _jbytes(
            [
                {
                    "type": "file",
                    "path": "shard.jsonl.gz",
                    "oid": "1" * 40,
                    "size": len(gz_bytes),
                    "lfs": {"oid": gz_sha, "size": len(gz_bytes), "pointerSize": 130},
                }
            ]
        ),
        resolve_url("model", "org", "weights", SHA_NEW, "shard.jsonl.gz"): gz_bytes,
    }
    ctx = FakeContext(hosts=HOSTS, answers=good_answers)
    adapter = HuggingfaceAdapter()
    await adapter.resolve(ctx, source)
    pin = Pin(kind="release", as_of=None, release=SHA_NEW)
    plan = await adapter.plan(ctx, source, pin)
    fetched = await adapter.fetch(ctx, plan)
    batches = [item async for item in adapter.normalize(ctx, source, fetched[0])]
    assert len(batches) == 1
    rs_name, batch = batches[0]
    assert rs_name == FILES
    assert batch.column("raw_sha256").to_pylist() == [f"sha256:{gz_sha}"]
    assert batch.column("content_sha256").to_pylist() == [
        f"sha256:{hashlib.sha256(plain).hexdigest()}"
    ]
    assert batch.column("license_key").to_pylist() == ["Apache-2.0"]

    # Corrupt bytes while tree still claims `gz_sha` -> `IntegrityError`.
    bad_answers = dict(good_answers)
    bad_answers[resolve_url("model", "org", "weights", SHA_NEW, "shard.jsonl.gz")] = (
        b"corrupted"
    )
    bad_ctx = FakeContext(hosts=HOSTS, answers=bad_answers)
    bad_adapter = HuggingfaceAdapter()
    await bad_adapter.resolve(bad_ctx, source)
    bad_plan = await bad_adapter.plan(bad_ctx, source, pin)
    bad_fetched = await bad_adapter.fetch(bad_ctx, bad_plan)
    with pytest.raises(IntegrityError, match="LFS SHA-256 mismatch"):
        _ = [
            item
            async for item in bad_adapter.normalize(bad_ctx, source, bad_fetched[0])
        ]


@pytest.mark.anyio
async def test_metadata_sha_mismatch_and_unplanned_normalize_errors() -> None:
    """SHA mismatch raises `UpstreamError`; unplanned artifacts fail."""
    recipe = f"""\
name = "hf-err"
version = "1"

[[source]]
id = "huggingface"
release = "{SHA_NEW}"

[source.select]
ids = ["dataset:org/d"]
"""
    source = _source(recipe)
    ctx = FakeContext(
        hosts=HOSTS,
        answers={
            revision_url("dataset", "org", "d", SHA_NEW): _jbytes(
                {"id": "org/d", "sha": SHA_EARLIER}
            )
        },
    )
    adapter = HuggingfaceAdapter()
    with pytest.raises(UpstreamError, match="returned SHA"):
        await adapter.plan(
            ctx, source, Pin(kind="release", as_of=None, release=SHA_NEW)
        )

    dummy_file_req = PlannedRequest(
        url=resolve_url("dataset", "org", "d", SHA_NEW, "x.txt"),
        response_class=ResponseClass.FILE,
        normalized=True,
    )
    dummy_api_req = PlannedRequest(
        url=revision_url("dataset", "org", "d", SHA_NEW),
        response_class=ResponseClass.API,
        normalized=True,
    )
    fake_digest = "sha256:" + "0" * 64
    for retrieved in (
        Retrieved(
            request=None,
            shown_url=dummy_api_req.url,
            raw_sha256=fake_digest,
            content_sha256=fake_digest,
            size=0,
            content_encoding=ContentEncoding.IDENTITY,
            body=b"{}",
        ),
        Retrieved(
            request=dummy_file_req,
            shown_url=dummy_file_req.url,
            raw_sha256=fake_digest,
            content_sha256=fake_digest,
            size=0,
            content_encoding=ContentEncoding.IDENTITY,
            body=None,
        ),
        Retrieved(
            request=dummy_api_req,
            shown_url=dummy_api_req.url,
            raw_sha256=fake_digest,
            content_sha256=fake_digest,
            size=0,
            content_encoding=ContentEncoding.IDENTITY,
            body=b"{}",
        ),
    ):
        with pytest.raises(InternalError):
            _ = [item async for item in adapter.normalize(ctx, source, retrieved)]
    assert REPOSITORIES == "huggingface.repositories"


@pytest.mark.anyio
async def test_edge_cases_empty_ids_missing_tree_and_missing_as_of() -> None:
    """Cover empty selection, missing single-repo `as_of`, and missing tree/meta."""
    no_ids = _source(
        """\
name = "hf-no-ids"
version = "1"

[[source]]
id = "huggingface"

[source.select]
record_sets = ["repositories"]
"""
    )
    empty_ctx = FakeContext(hosts=HOSTS, answers={})
    adapter = HuggingfaceAdapter()
    assert (await adapter.resolve(empty_ctx, no_ids)).releases is None

    single_as_of = _source(
        """\
name = "hf-missing-as-of"
version = "1"

[[source]]
id = "huggingface"
as_of = 2024-01-01

[source.select]
ids = ["dataset:org/absent"]
"""
    )
    assert (await adapter.resolve(empty_ctx, single_as_of)).releases == ()

    # Revision exists but tree returns 404 -> recorded as `not_found`.
    missing_tree_source = _source(
        f"""\
name = "hf-no-tree"
version = "1"

[[source]]
id = "huggingface"
release = "{SHA_NEW}"

[source.select]
ids = ["dataset:org/d", "dataset:org/no-meta"]
"""
    )
    partial_ctx = FakeContext(
        hosts=HOSTS,
        answers={
            revision_url("dataset", "org", "d", SHA_NEW): _jbytes(
                {"id": "org/d", "sha": SHA_NEW}
            )
        },
    )
    plan = await adapter.plan(
        partial_ctx,
        missing_tree_source,
        Pin(kind="release", as_of=None, release=SHA_NEW),
    )
    assert plan.requests == ()
    assert dict(plan.missing) == {
        "dataset:org/d": "not_found",
        "dataset:org/no-meta": "not_found",
    }
