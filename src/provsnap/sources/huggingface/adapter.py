# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in Hugging Face Hub adapter (`HuggingfaceAdapter`, ADR 0097)."""

import datetime as dt
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, override
from urllib.parse import quote

import pyarrow as pa

from provsnap._core.dates import Precision
from provsnap._core.errors import IntegrityError, InternalError, UpstreamError
from provsnap._core.records import MAX_RECORD_ID_LENGTH
from provsnap._core.values import date_of, parse_date_string
from provsnap.sources import (
    AdapterContext,
    BaseAdapter,
    Ceilings,
    ColumnRole,
    MissingReason,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Release,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap.sources.huggingface.responses import (
    COMMIT_SHA_PATTERN,
    CommitInfo,
    RepoMetadata,
    TreeFile,
    commit_timestamp_utc,
    parse_commits,
    parse_repo_metadata,
    parse_tree,
)

__all__ = [
    "AWS_CDN_EU_HOST",
    "AWS_CDN_US_HOST",
    "CAS_BRIDGE_HOST",
    "CDN_LFS_EU_HOST",
    "CDN_LFS_HOST",
    "CDN_LFS_US_HOST",
    "FILES",
    "FILES_SCHEMA",
    "FILE_ID_PREFIX",
    "HOSTS",
    "HUB_HOST",
    "MAX_BYTES",
    "MAX_REQUESTS",
    "REPOSITORIES",
    "REPOSITORIES_SCHEMA",
    "REPO_ID_PATTERN",
    "REPO_ID_PREFIX",
    "TRANSFER_XETHUB_HOST",
    "HuggingfaceAdapter",
    "commits_url",
    "file_record_id",
    "parse_repo_id",
    "repo_record_id",
    "resolve_url",
    "revision_url",
    "tree_url",
]

HUB_HOST: Final = "https://huggingface.co"
CDN_LFS_HOST: Final = "https://cdn-lfs.hf.co"
CDN_LFS_US_HOST: Final = "https://cdn-lfs-us-1.hf.co"
CDN_LFS_EU_HOST: Final = "https://cdn-lfs-eu-1.hf.co"
CAS_BRIDGE_HOST: Final = "https://cas-bridge.xethub.hf.co"
TRANSFER_XETHUB_HOST: Final = "https://transfer.xethub.hf.co"
AWS_CDN_US_HOST: Final = "https://us.aws.cdn.hf.co"
AWS_CDN_EU_HOST: Final = "https://eu.aws.cdn.hf.co"

HOSTS: Final = (
    HUB_HOST,
    CDN_LFS_HOST,
    CDN_LFS_US_HOST,
    CDN_LFS_EU_HOST,
    CAS_BRIDGE_HOST,
    TRANSFER_XETHUB_HOST,
    AWS_CDN_US_HOST,
    AWS_CDN_EU_HOST,
)

MAX_REQUESTS: Final = 500
"""Default per-host request ceiling for `huggingface`."""

MAX_BYTES: Final = 4 * 1024 * 1024 * 1024
"""Default byte ceiling for `huggingface` file downloads (4 GiB)."""

REPO_ID_PATTERN: Final = (
    r"^(?:dataset|model):[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
"""Canonical selection ID pattern: `<dataset|model>:<owner>/<repo>`."""

REPOSITORIES: Final = "huggingface.repositories"
FILES: Final = "huggingface.files"

REPO_ID_PREFIX: Final = "hf.repo"
FILE_ID_PREFIX: Final = "hf.file"

_NOT_FOUND: Final = 404
_COMMIT_SHA = re.compile(COMMIT_SHA_PATTERN, re.ASCII)
_REPO_ID = re.compile(REPO_ID_PATTERN, re.ASCII)

_RESERVED = (
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32(), nullable=True),
    pa.field("_public_precision", pa.string(), nullable=False),
)

REPOSITORIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("repo_id", pa.string(), nullable=False),
        pa.field("repo_type", pa.string(), nullable=False),
        pa.field("revision", pa.string(), nullable=False),
        pa.field("last_modified", pa.date32(), nullable=True),
        pa.field("card_license", pa.list_(pa.string()), nullable=False),
        pa.field("license_key", pa.string(), nullable=True),
        pa.field("gated", pa.bool_(), nullable=False),
        pa.field("file_count", pa.int64(), nullable=False),
    ]
)

FILES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("repo_id", pa.string(), nullable=False),
        pa.field("repo_ref", pa.string(), nullable=False),
        pa.field("revision", pa.string(), nullable=False),
        pa.field("path", pa.string(), nullable=False),
        pa.field("license_key", pa.string(), nullable=True),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("raw_sha256", pa.string(), nullable=False),
        pa.field("raw_size", pa.int64(), nullable=False),
    ]
)

_REPOSITORIES_DECLARATION = RecordSetDeclaration(
    schema=REPOSITORIES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": ColumnRole(
            role="date.public",
            basis="created_at",
            bound="exact",
            accession=True,
        ),
        "last_modified": ColumnRole(
            role="date.modified",
            basis="last_modified",
            bound="exact",
        ),
    },
    hashed=frozenset(REPOSITORIES_SCHEMA.names),
    id_prefix=REPO_ID_PREFIX,
    tier="exact",
    inputs="observed",
    selected_by="repo_id",
)

_FILES_DECLARATION = RecordSetDeclaration(
    schema=FILES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": ColumnRole(
            role="date.public",
            basis="commit_date",
            bound="exact",
            accession=False,
        ),
        "repo_ref": ColumnRole(role="ref", ref_to=REPOSITORIES),
    },
    hashed=frozenset(FILES_SCHEMA.names) - {"raw_sha256", "raw_size"},
    id_prefix=FILE_ID_PREFIX,
    tier="exact",
    inputs="observed",
    selected_by="repo_id",
)


def parse_repo_id(repo_id: str) -> tuple[str, str, str]:
    """Split a canonical Hugging Face repository ID into `(kind, owner, repo)`.

    Args:
        repo_id: Canonical ID such as `"dataset:scikit-learn/iris"`.

    Returns:
        `(kind, owner, repo)` tuple.

    Raises:
        InternalError: If `repo_id` does not match `REPO_ID_PATTERN`.
    """
    if _REPO_ID.fullmatch(repo_id) is None:
        msg = f"invalid Hugging Face repository ID: {repo_id!r}"
        raise InternalError(msg)
    kind, rest = repo_id.split(":", 1)
    owner, repo = rest.split("/", 1)
    return kind, owner, repo


def commits_url(kind: str, owner: str, repo: str) -> str:
    """Return the commit listing URL on `main` for one repository.

    Args:
        kind: Repository kind (`dataset` or `model`).
        owner: Repository owner or organization.
        repo: Repository name.

    Returns:
        The HTTPS URL on `huggingface.co`.
    """
    return f"{HUB_HOST}/api/{kind}s/{owner}/{repo}/commits/main"


def revision_url(kind: str, owner: str, repo: str, sha: str) -> str:
    """Return the revision metadata URL for one repository and commit SHA.

    Args:
        kind: Repository kind (`dataset` or `model`).
        owner: Repository owner or organization.
        repo: Repository name.
        sha: 40-character lowercase hexadecimal commit SHA.

    Returns:
        The HTTPS URL on `huggingface.co`.
    """
    return f"{HUB_HOST}/api/{kind}s/{owner}/{repo}/revision/{sha}"


def tree_url(kind: str, owner: str, repo: str, sha: str) -> str:
    """Return the recursive file tree URL for one repository and commit SHA.

    Args:
        kind: Repository kind (`dataset` or `model`).
        owner: Repository owner or organization.
        repo: Repository name.
        sha: 40-character lowercase hexadecimal commit SHA.

    Returns:
        The HTTPS URL on `huggingface.co`.
    """
    return f"{HUB_HOST}/api/{kind}s/{owner}/{repo}/tree/{sha}?recursive=true"


def resolve_url(kind: str, owner: str, repo: str, sha: str, path: str) -> str:
    """Return the pinned file download URL for one file in a repository.

    Args:
        kind: Repository kind (`dataset` or `model`).
        owner: Repository owner or organization.
        repo: Repository name.
        sha: 40-character lowercase hexadecimal commit SHA.
        path: POSIX file path relative to the repository root.

    Returns:
        The HTTPS URL on `huggingface.co`.
    """
    prefix = "datasets/" if kind == "dataset" else ""
    encoded = quote(path, safe="/-._~")
    return f"{HUB_HOST}/{prefix}{owner}/{repo}/resolve/{sha}/{encoded}"


def repo_record_id(repo_id: str) -> str:
    """Return the `_id` for one `huggingface.repositories` record.

    Args:
        repo_id: Canonical repository ID (`<kind>:<owner>/<repo>`).

    Returns:
        Record ID `hf.repo:<kind>:<owner>/<repo>`.
    """
    return f"{REPO_ID_PREFIX}:{repo_id}"


def file_record_id(repo_id: str, path: str) -> str:
    """Return the `_id` for one `huggingface.files` record.

    Args:
        repo_id: Canonical repository ID (`<kind>:<owner>/<repo>`).
        path: POSIX file path relative to the repository root.

    Returns:
        Record ID `hf.file:<kind>:<owner>/<repo>:<percent_encoded_path>`.

    Raises:
        UpstreamError: If the encoded `_id` exceeds 255 bytes.
    """
    encoded = quote(path, safe="-._~/")
    record_id = f"{FILE_ID_PREFIX}:{repo_id}:{encoded}"
    if len(record_id) > MAX_RECORD_ID_LENGTH:
        msg = (
            "Hugging Face file path produces a record _id longer than"
            f" {MAX_RECORD_ID_LENGTH} bytes"
        )
        raise UpstreamError(msg)
    return record_id


@dataclass(frozen=True, slots=True, kw_only=True)
class _RepoTarget:
    repo_id: str
    repo_type: str
    revision: str
    file_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _FileTarget:
    repo_id: str
    revision: str
    path: str
    commit_date: dt.date | None
    license_key: str | None
    lfs_sha256: str | None


class HuggingfaceAdapter(BaseAdapter):
    """Built-in source adapter for the Hugging Face Hub (ADR 0097)."""

    id: str = "huggingface"
    hosts: tuple[str, ...] = HOSTS
    normalize_version: int = 1
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType(
        {
            REPOSITORIES: _REPOSITORIES_DECLARATION,
            FILES: _FILES_DECLARATION,
        }
    )
    selection: SelectionRule | None = SelectionRule(
        parts=frozenset({"ids", "ids_file", "record_sets"}),
        id_pattern=REPO_ID_PATTERN,
        default_record_sets=frozenset({"repositories", "files"}),
    )
    ceilings: Ceilings = Ceilings(
        max_requests=dict.fromkeys(HOSTS, MAX_REQUESTS),
        max_bytes=MAX_BYTES,
    )

    def __init__(self) -> None:
        """Initialize per-run commit cache and target metadata maps."""
        self._commits_cache: dict[str, tuple[CommitInfo, ...] | None] = {}
        self._repo_targets: dict[str, _RepoTarget] = {}
        self._file_targets: dict[str, _FileTarget] = {}

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Resolve commit releases or rolling state for the selected repositories.

        Args:
            context: The adapter's context.
            source: Normalized `huggingface` source.

        Returns:
            `Resolution` matching single-repo SHA, single-repo `as_of`,
            multi-repo `as_of`, or rolling mode.
        """
        self._commits_cache = {}
        repo_ids = source.ids or ()
        if not repo_ids:
            return Resolution(releases=None, upstream_state=None)
        if len(repo_ids) == 1:
            return await self._resolve_single(context, source, repo_ids[0])
        return await self._resolve_multiple(context, source, repo_ids)

    async def _resolve_single(
        self, context: AdapterContext, source: NormalizedSource, repo_id: str
    ) -> Resolution:
        commits = await self._fetch_commits(context, repo_id)
        if source.as_of is None and source.release is None:
            latest = (
                _newest_commit(commits).sha if commits is not None and commits else None
            )
            return Resolution(releases=None, upstream_state=latest)
        if source.release is not None:
            return await self._resolve_single_release(
                context, repo_id, source.release, commits
            )
        # `source.as_of is not None`: keep only the newest commit per UTC day so
        # `resolve_pin` breaks same-day ties chronologically instead of by SHA.
        if commits is None or not commits:
            return Resolution(releases=(), upstream_state=None)
        per_day = _newest_per_day(commits)
        releases = tuple(Release(release=c.sha, date=c.date) for c in per_day)
        return Resolution(releases=releases, upstream_state=_newest_commit(commits).sha)

    async def _resolve_single_release(
        self,
        context: AdapterContext,
        repo_id: str,
        stated_release: str,
        commits: tuple[CommitInfo, ...] | None,
    ) -> Resolution:
        known = list(commits or ())
        listed: dict[str, Release] = {
            c.sha: Release(release=c.sha, date=c.date) for c in known
        }
        if (
            stated_release not in listed
            and _COMMIT_SHA.fullmatch(stated_release) is not None
        ):
            kind, owner, repo = parse_repo_id(repo_id)
            meta = await _fetch_metadata_or_none(
                context, kind, owner, repo, stated_release
            )
            if meta is not None:
                fallback_date = meta.last_modified or meta.created_at
                if fallback_date is None and known:
                    fallback_date = date_of(parse_date_string(known[-1].date))
                if fallback_date is not None:
                    listed[meta.sha] = Release(
                        release=meta.sha, date=fallback_date.isoformat()
                    )
        latest = (
            _newest_commit(commits).sha if commits is not None and commits else None
        )
        return Resolution(releases=tuple(listed.values()), upstream_state=latest)

    async def _resolve_multiple(
        self,
        context: AdapterContext,
        source: NormalizedSource,
        repo_ids: tuple[str, ...],
    ) -> Resolution:
        if source.as_of is None and source.release is None:
            return Resolution(releases=None, upstream_state=None)
        if source.release is not None:
            return Resolution(releases=(), upstream_state=None)
        days: set[str] = set()
        for repo_id in repo_ids:
            commits = await self._fetch_commits(context, repo_id)
            if commits is not None:
                days.update(c.date for c in commits)
        releases = tuple(Release(release=day, date=day) for day in sorted(days))
        return Resolution(releases=releases, upstream_state=None)

    async def _fetch_commits(
        self, context: AdapterContext, repo_id: str
    ) -> tuple[CommitInfo, ...] | None:
        if repo_id in self._commits_cache:
            return self._commits_cache[repo_id]
        kind, owner, repo = parse_repo_id(repo_id)
        try:
            retrieved = await context.read_api(commits_url(kind, owner, repo))
        except UpstreamError as error:
            if error.status == _NOT_FOUND:
                self._commits_cache[repo_id] = None
                return None
            raise
        commits = parse_commits(_body(retrieved))
        self._commits_cache[repo_id] = commits
        return commits

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Resolve each repository revision, read its tree, and plan fetches.

        Args:
            context: The adapter's context.
            source: Normalized `huggingface` source.
            pin: The resolved pin.

        Returns:
            Planned metadata and file requests plus missing repositories.
        """
        self._repo_targets = {}
        self._file_targets = {}
        requests: list[PlannedRequest] = []
        missing: dict[str, MissingReason] = {}
        repo_ids = source.ids or ()
        want_repos = "repositories" in source.record_sets
        want_files = "files" in source.record_sets

        for repo_id in repo_ids:
            kind, owner, repo = parse_repo_id(repo_id)
            resolved = await self._select_revision(context, repo_id, len(repo_ids), pin)
            if isinstance(resolved, str):
                missing[repo_id] = _as_missing_reason(resolved)
                continue
            target_sha, commit_date = resolved
            meta = await _fetch_metadata_or_none(context, kind, owner, repo, target_sha)
            if meta is None:
                missing[repo_id] = "not_found"
                continue
            tree = await _fetch_tree_or_none(context, kind, owner, repo, target_sha)
            if tree is None:
                missing[repo_id] = "not_found"
                continue
            effective_commit_date = commit_date or meta.last_modified or meta.created_at
            self._append_repo_requests(
                requests=requests,
                repo_id=repo_id,
                meta=meta,
                tree=tree,
                commit_date=effective_commit_date,
                want_repos=want_repos,
                want_files=want_files,
            )

        return Plan(requests=tuple(requests), missing=missing)

    async def _select_revision(
        self,
        context: AdapterContext,
        repo_id: str,
        repo_count: int,
        pin: Pin,
    ) -> tuple[str, dt.date | None] | MissingReason:
        if pin.kind == "release":
            if pin.release is None:  # pragma: no cover - Pin validator enforces this
                msg = "release pin lacks a release identifier"
                raise InternalError(msg)
            return pin.release, _commit_date_for_sha(
                self._commits_cache.get(repo_id), pin.release
            )
        if pin.kind == "as_of":
            return await self._select_as_of_revision(context, repo_id, repo_count, pin)
        commits = await self._fetch_commits(context, repo_id)
        if commits is None or not commits:
            return "not_found"
        latest = _newest_commit(commits)
        return latest.sha, date_of(parse_date_string(latest.date))

    async def _select_as_of_revision(
        self,
        context: AdapterContext,
        repo_id: str,
        repo_count: int,
        pin: Pin,
    ) -> tuple[str, dt.date | None] | MissingReason:
        if repo_count == 1 and pin.release is not None:
            return pin.release, _commit_date_for_sha(
                self._commits_cache.get(repo_id), pin.release
            )
        if pin.as_of is None:  # pragma: no cover - Pin validator enforces this
            msg = "as_of pin lacks an as_of date"
            raise InternalError(msg)
        commits = await self._fetch_commits(context, repo_id)
        if commits is None:
            return "not_found"
        chosen = _newest_on_or_before(commits, pin.as_of)
        if chosen is None:
            return "after_pin" if commits else "not_found"
        return chosen.sha, date_of(parse_date_string(chosen.date))

    def _append_repo_requests(  # noqa: PLR0913 - structured per-repo planning inputs
        self,
        *,
        requests: list[PlannedRequest],
        repo_id: str,
        meta: RepoMetadata,
        tree: tuple[TreeFile, ...],
        commit_date: dt.date | None,
        want_repos: bool,
        want_files: bool,
    ) -> None:
        kind, owner, repo = parse_repo_id(repo_id)
        if want_repos:
            meta_url = revision_url(kind, owner, repo, meta.sha)
            requests.append(
                PlannedRequest(
                    url=meta_url,
                    response_class=ResponseClass.API,
                    normalized=True,
                )
            )
            self._repo_targets[meta_url] = _RepoTarget(
                repo_id=repo_id,
                repo_type=kind,
                revision=meta.sha,
                file_count=len(tree),
            )
        if want_files:
            for entry in tree:
                # Validate record _id length early during planning.
                file_record_id(repo_id, entry.path)
                url = resolve_url(kind, owner, repo, meta.sha, entry.path)
                requests.append(
                    PlannedRequest(
                        url=url,
                        response_class=ResponseClass.FILE,
                        normalized=True,
                        size=entry.size,
                    )
                )
                self._file_targets[url] = _FileTarget(
                    repo_id=repo_id,
                    revision=meta.sha,
                    path=entry.path,
                    commit_date=commit_date,
                    license_key=meta.license_key,
                    lfs_sha256=entry.lfs_sha256,
                )

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Normalize one repository metadata response or one downloaded file.

        Args:
            context: The adapter's context.
            source: Normalized `huggingface` source.
            retrieved: One fetched metadata response or downloaded file blob.

        Yields:
            `(record_set_name, RecordBatch)` pairs matching declared schemas.

        Raises:
            InternalError: If `retrieved` was not planned by this adapter.
            IntegrityError: If a downloaded LFS file's SHA-256 disagrees with
                the tree-reported `lfs.oid`.
        """
        _ = (context, source)
        request = retrieved.request
        if request is None or not request.normalized:
            msg = "Hugging Face normalize received an unplanned artifact"
            raise InternalError(msg)
        if request.response_class is ResponseClass.FILE:
            target = self._file_targets.get(request.url)
            if target is None:
                msg = "Hugging Face normalize received an unknown file artifact"
                raise InternalError(msg)
            _verify_lfs_digest(target, retrieved)
            yield FILES, _file_batch(target, retrieved)
            return
        repo_target = self._repo_targets.get(request.url)
        if repo_target is None:
            msg = "Hugging Face normalize received an unknown metadata artifact"
            raise InternalError(msg)
        meta = parse_repo_metadata(_body(retrieved), repo_type=repo_target.repo_type)
        yield REPOSITORIES, _repository_batch(repo_target, meta)


def _body(retrieved: Retrieved) -> bytes:
    if retrieved.body is None:
        msg = "the context answered an API read without its body"
        raise InternalError(msg)
    return retrieved.body


def _as_missing_reason(reason: str) -> MissingReason:
    if reason == "after_pin":
        return "after_pin"
    return "not_found"


async def _fetch_metadata_or_none(
    context: AdapterContext, kind: str, owner: str, repo: str, sha: str
) -> RepoMetadata | None:
    try:
        retrieved = await context.read_api(revision_url(kind, owner, repo, sha))
    except UpstreamError as error:
        if error.status == _NOT_FOUND:
            return None
        raise
    meta = parse_repo_metadata(_body(retrieved), repo_type=kind)
    if meta.sha != sha:
        msg = (
            f"Hugging Face revision metadata returned SHA {meta.sha}"
            f" instead of requested {sha}"
        )
        raise UpstreamError(msg)
    return meta


async def _fetch_tree_or_none(
    context: AdapterContext, kind: str, owner: str, repo: str, sha: str
) -> tuple[TreeFile, ...] | None:
    try:
        retrieved = await context.read_api(tree_url(kind, owner, repo, sha))
    except UpstreamError as error:
        if error.status == _NOT_FOUND:
            return None
        raise
    return parse_tree(_body(retrieved))


def _newest_commit(commits: tuple[CommitInfo, ...]) -> CommitInfo:
    return max(commits, key=lambda c: (commit_timestamp_utc(c), c.sha))


def _newest_per_day(commits: tuple[CommitInfo, ...]) -> tuple[CommitInfo, ...]:
    by_day: dict[str, tuple[dt.datetime, CommitInfo]] = {}
    for commit in commits:
        ts = commit_timestamp_utc(commit)
        current = by_day.get(commit.date)
        if current is None or (ts, commit.sha) > (current[0], current[1].sha):
            by_day[commit.date] = (ts, commit)
    return tuple(by_day[day][1] for day in sorted(by_day))


def _newest_on_or_before(
    commits: tuple[CommitInfo, ...], cutoff: str
) -> CommitInfo | None:
    cutoff_day = parse_date_string(cutoff)
    eligible = [c for c in commits if parse_date_string(c.date) <= cutoff_day]
    if not eligible:
        return None
    return max(eligible, key=lambda c: (commit_timestamp_utc(c), c.sha))


def _commit_date_for_sha(
    commits: tuple[CommitInfo, ...] | None, sha: str
) -> dt.date | None:
    if commits is None:
        return None
    for commit in commits:
        if commit.sha == sha:
            return date_of(parse_date_string(commit.date))
    return None


def _verify_lfs_digest(target: _FileTarget, retrieved: Retrieved) -> None:
    if target.lfs_sha256 is None:
        return
    expected = f"sha256:{target.lfs_sha256}"
    if retrieved.raw_sha256 != expected:
        msg = (
            f"Hugging Face LFS SHA-256 mismatch for {target.repo_id}:"
            f"{target.path}: expected {expected}, got {retrieved.raw_sha256}"
        )
        raise IntegrityError(msg)


def _repository_batch(target: _RepoTarget, meta: RepoMetadata) -> pa.RecordBatch:
    precision = (
        Precision.DAY.value if meta.created_at is not None else Precision.UNKNOWN.value
    )
    row = {
        "_id": repo_record_id(target.repo_id),
        "_public_on": meta.created_at,
        "_public_precision": precision,
        "repo_id": target.repo_id,
        "repo_type": meta.repo_type,
        "revision": meta.sha,
        "last_modified": meta.last_modified,
        "card_license": list(meta.card_licenses),
        "license_key": meta.license_key,
        "gated": meta.gated,
        "file_count": target.file_count,
    }
    return pa.RecordBatch.from_pylist([row], schema=REPOSITORIES_SCHEMA)


def _file_batch(target: _FileTarget, retrieved: Retrieved) -> pa.RecordBatch:
    precision = (
        Precision.DAY.value
        if target.commit_date is not None
        else Precision.UNKNOWN.value
    )
    row = {
        "_id": file_record_id(target.repo_id, target.path),
        "_public_on": target.commit_date,
        "_public_precision": precision,
        "repo_id": target.repo_id,
        "repo_ref": repo_record_id(target.repo_id),
        "revision": target.revision,
        "path": target.path,
        "license_key": target.license_key,
        "content_sha256": retrieved.content_sha256,
        "raw_sha256": retrieved.raw_sha256,
        "raw_size": retrieved.size,
    }
    return pa.RecordBatch.from_pylist([row], schema=FILES_SCHEMA)
