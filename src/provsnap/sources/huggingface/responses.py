# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure strict parsers for Hugging Face Hub REST API responses (ADR 0068, ADR 0097)."""

import datetime as dt
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from provsnap._core.canonical import (
    MAX_INTEGER,
    ascii_lowercase,
    check_string,
    decode_utf8,
)
from provsnap._core.dates import utc_day
from provsnap._core.errors import DataError, UpstreamError
from provsnap._core.json_text import check_text_depth
from provsnap._core.values import (
    date_of,
    float64_from_decimal_text,
    int_from_integer_text,
)

__all__ = [
    "COMMIT_SHA_PATTERN",
    "SPDX_LICENSE_MAP",
    "CommitInfo",
    "RepoMetadata",
    "TreeFile",
    "commit_timestamp_utc",
    "normalize_hf_license",
    "parse_commits",
    "parse_repo_metadata",
    "parse_tree",
]

COMMIT_SHA_PATTERN: Final = r"^[0-9a-f]{40}$"
"""Pattern matching a full 40-character lowercase hexadecimal Git commit SHA."""

_COMMIT_SHA = re.compile(COMMIT_SHA_PATTERN, re.ASCII)
_LFS_SHA256 = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_GIT_OID = re.compile(r"^[0-9a-f]{40,64}$", re.ASCII)
_VALID_REPO_TYPES: Final = frozenset({"dataset", "model"})
_VALID_GATED_STRINGS: Final = frozenset({"auto", "manual"})
_VALID_TREE_TYPES: Final = frozenset({"file", "directory"})

SPDX_LICENSE_MAP: Final[Mapping[str, str]] = MappingProxyType(
    {
        "apache-2.0": "Apache-2.0",
        "bsd-3-clause": "BSD-3-Clause",
        "cc-by-4.0": "CC-BY-4.0",
        "cc-by-nc-4.0": "CC-BY-NC-4.0",
        "cc-by-nc-nd-4.0": "CC-BY-NC-ND-4.0",
        "cc-by-sa-4.0": "CC-BY-SA-4.0",
        "cc0-1.0": "CC0-1.0",
        "mit": "MIT",
    }
)
"""Canonical SPDX license IDs recognized from lowercase Hugging Face card tags."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitInfo:
    """One commit from `/api/{kind}s/{owner}/{repo}/commits/main`.

    Attributes:
        sha: 40-character lowercase hexadecimal Git commit SHA.
        date: UTC calendar date (`YYYY-MM-DD`) of the commit timestamp.
        timestamp: Original RFC 3339 commit timestamp string.
    """

    sha: str
    date: str
    timestamp: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RepoMetadata:
    """Repository metadata from `/api/{kind}s/{owner}/{repo}/revision/{sha}`.

    Attributes:
        repo_id: Canonical repository ID (`<kind>:<owner>/<repo>`).
        repo_type: Repository kind (`dataset` or `model`).
        sha: 40-character lowercase hexadecimal Git commit SHA.
        created_at: UTC creation date, or `None` when omitted upstream.
        last_modified: UTC last-modified date, or `None` when omitted upstream.
        card_licenses: Deduplicated sorted license tags declared in card metadata.
        license_key: Single recognized canonical SPDX ID, or `None` conservatively.
        gated: Whether access to the repository is gated.
    """

    repo_id: str
    repo_type: str
    sha: str
    created_at: dt.date | None
    last_modified: dt.date | None
    card_licenses: tuple[str, ...]
    license_key: str | None
    gated: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class TreeFile:
    """One file entry from `/api/{kind}s/{owner}/{repo}/tree/{sha}?recursive=true`.

    Attributes:
        path: POSIX path relative to the repository root.
        size: Declared file size in bytes.
        oid: Git object ID reported in the tree listing.
        lfs_sha256: Lowercase 64-hex SHA-256 digest when backed by Git LFS, else `None`.
        lfs_size: Declared LFS size in bytes when backed by Git LFS, else `None`.
    """

    path: str
    size: int
    oid: str
    lfs_sha256: str | None
    lfs_size: int | None


def normalize_hf_license(tag: str) -> str | None:
    """Normalize a Hugging Face license tag to a curated canonical SPDX ID.

    Args:
        tag: Raw license string from repository card metadata or tags.

    Returns:
        Canonical SPDX identifier when recognized, otherwise `None`.
    """
    cleaned = ascii_lowercase(tag.strip())
    return SPDX_LICENSE_MAP.get(cleaned)


def commit_timestamp_utc(commit: CommitInfo) -> dt.datetime:
    """Parse a validated `CommitInfo.timestamp` as an aware UTC `datetime`.

    Args:
        commit: Validated commit entry.

    Returns:
        UTC `datetime` for deterministic chronological ordering.
    """
    return _parse_rfc3339_utc(commit.timestamp, "commit timestamp")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            msg = "Hugging Face JSON object repeats a key"
            raise UpstreamError(msg)
        obj[key] = value
    return obj


def _reject_constant(token: str) -> object:
    msg = f"Hugging Face JSON response holds {token}, which is not valid JSON"
    raise UpstreamError(msg)


def _load_json(raw: bytes, what: str) -> object:
    try:
        text = decode_utf8(raw)
        check_text_depth(text)
    except DataError:
        msg = f"Hugging Face {what} response is not valid UTF-8 or exceeds depth limit"
        raise UpstreamError(msg) from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_float=float64_from_decimal_text,
            parse_int=int_from_integer_text,
            parse_constant=_reject_constant,
        )
    except (DataError, json.JSONDecodeError):
        msg = f"Hugging Face {what} response is not valid JSON"
        raise UpstreamError(msg) from None


def _req_mapping(value: object, what: str) -> dict[str, object]:
    if type(value) is not dict:
        msg = f"Hugging Face {what} must be a JSON object"
        raise UpstreamError(msg)
    return {str(k): v for k, v in value.items()}


def _req_list(value: object, what: str) -> Sequence[object]:
    if type(value) is not list:
        msg = f"Hugging Face {what} must be a JSON array"
        raise UpstreamError(msg)
    return value


def _req_str(value: object, what: str) -> str:
    if type(value) is not str or not value:
        msg = f"Hugging Face {what} must be a non-empty string"
        raise UpstreamError(msg)
    try:
        return check_string(value)
    except DataError:
        msg = f"Hugging Face {what} holds invalid Unicode"
        raise UpstreamError(msg) from None


def _req_nonneg_int(value: object, what: str) -> int:
    if type(value) is not int or value < 0 or value > MAX_INTEGER:
        msg = f"Hugging Face {what} must be an integer from 0 to {MAX_INTEGER}"
        raise UpstreamError(msg)
    return value


def _req_sha(value: object, what: str) -> str:
    sha = _req_str(value, what)
    if _COMMIT_SHA.fullmatch(sha) is None:
        msg = f"Hugging Face {what} must be a 40-character lowercase hex SHA"
        raise UpstreamError(msg)
    return sha


def _parse_rfc3339_utc(raw: str, what: str) -> dt.datetime:
    # Validate through the core's RFC 3339 parser first.
    try:
        utc_day(raw)
    except DataError:
        msg = f"Hugging Face {what} is not a valid RFC 3339 timestamp"
        raise UpstreamError(msg) from None
    normalized = raw.replace("z", "Z")
    # Handle leap second `:60` conservatively by clamping to `:59` for sorting.
    if ":60" in normalized:
        normalized = normalized.replace(":60", ":59", 1)
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        msg = f"Hugging Face {what} is not a valid RFC 3339 timestamp"
        raise UpstreamError(msg) from None
    if parsed.tzinfo is None:
        msg = f"Hugging Face {what} must include a timezone offset or Z"
        raise UpstreamError(msg)
    return parsed.astimezone(dt.UTC)


def _parse_timestamp_date(value: object, what: str) -> dt.date:
    ts = _req_str(value, what)
    try:
        day = utc_day(ts)
    except DataError:
        msg = f"Hugging Face {what} is not a valid RFC 3339 timestamp"
        raise UpstreamError(msg) from None
    return date_of(day)


def _parse_opt_timestamp_date(value: object, what: str) -> dt.date | None:
    if value is None:
        return None
    return _parse_timestamp_date(value, what)


def _parse_gated(value: object, what: str) -> bool:
    if value is None:
        return False
    if type(value) is bool:
        return value
    if type(value) is str and value in _VALID_GATED_STRINGS:
        return True
    msg = f"Hugging Face {what} must be a boolean or 'auto'/'manual'"
    raise UpstreamError(msg)


def _card_data_licenses(raw_card: object, what: str) -> set[str]:
    if raw_card is None:
        return set()
    card = _req_mapping(raw_card, f"{what}.cardData")
    raw_license = card.get("license")
    if raw_license is None:
        return set()
    if type(raw_license) is str:
        cleaned = _req_str(raw_license, f"{what}.cardData.license").strip()
        return {cleaned} if cleaned else set()
    if type(raw_license) is list:
        return {
            cleaned
            for idx, item in enumerate(raw_license)
            if (cleaned := _req_str(item, f"{what}.cardData.license[{idx}]").strip())
        }
    msg = f"Hugging Face {what}.cardData.license must be a string or list"
    raise UpstreamError(msg)


def _tag_licenses(raw_tags: object, what: str) -> set[str]:
    if raw_tags is None:
        return set()
    tags = _req_list(raw_tags, f"{what}.tags")
    found: set[str] = set()
    for idx, item in enumerate(tags):
        tag = _req_str(item, f"{what}.tags[{idx}]")
        if tag.startswith("license:"):
            suffix = tag.removeprefix("license:").strip()
            if suffix:
                found.add(suffix)
    return found


def _extract_card_licenses(obj: Mapping[str, object], what: str) -> tuple[str, ...]:
    found = _card_data_licenses(obj.get("cardData"), what)
    if not found:
        found = _tag_licenses(obj.get("tags"), what)
    return tuple(sorted(found))


def _conservative_license_key(card_licenses: tuple[str, ...]) -> str | None:
    if len(card_licenses) != 1:
        return None
    return normalize_hf_license(card_licenses[0])


def _check_file_path(path: str, what: str) -> str:
    if path.startswith("/") or path.endswith("/") or "\\" in path:
        msg = f"Hugging Face {what} holds an unsafe file path"
        raise UpstreamError(msg)
    segments = path.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        msg = f"Hugging Face {what} holds an invalid path segment"
        raise UpstreamError(msg)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):  # noqa: PLR2004 - ASCII control chars
        msg = f"Hugging Face {what} holds a control character"
        raise UpstreamError(msg)
    return path


def parse_commits(raw: bytes) -> tuple[CommitInfo, ...]:
    """Parse `/api/{kind}s/{owner}/{repo}/commits/main` strictly.

    Args:
        raw: Response body bytes.

    Returns:
        Tuple of `CommitInfo` entries in upstream order.

    Raises:
        UpstreamError: If the payload is not valid JSON or breaks the schema.
    """
    what = "commits listing"
    items = _req_list(_load_json(raw, what), what)
    commits: list[CommitInfo] = []
    for idx, item in enumerate(items):
        entry = _req_mapping(item, f"{what}[{idx}]")
        sha = _req_sha(entry.get("id"), f"{what}[{idx}].id")
        timestamp = _req_str(entry.get("date"), f"{what}[{idx}].date")
        dt_utc = _parse_rfc3339_utc(timestamp, f"{what}[{idx}].date")
        commits.append(
            CommitInfo(sha=sha, date=dt_utc.date().isoformat(), timestamp=timestamp)
        )
    return tuple(commits)


def parse_repo_metadata(raw: bytes, *, repo_type: str) -> RepoMetadata:
    """Parse `/api/{kind}s/{owner}/{repo}/revision/{sha}` strictly.

    Args:
        raw: Response body bytes.
        repo_type: Expected repository kind (`dataset` or `model`).

    Returns:
        Parsed `RepoMetadata`.

    Raises:
        UpstreamError: If the payload is malformed or missing required fields.
    """
    if repo_type not in _VALID_REPO_TYPES:
        msg = f"unsupported Hugging Face repository type: {repo_type!r}"
        raise UpstreamError(msg)
    what = "repository metadata"
    obj = _req_mapping(_load_json(raw, what), what)
    raw_id = _req_str(obj.get("id"), f"{what}.id")
    if "/" not in raw_id or raw_id.startswith("/") or raw_id.endswith("/"):
        msg = f"Hugging Face {what}.id must be of the form owner/repo"
        raise UpstreamError(msg)
    sha = _req_sha(obj.get("sha"), f"{what}.sha")
    created_at = _parse_opt_timestamp_date(obj.get("createdAt"), f"{what}.createdAt")
    last_modified = _parse_opt_timestamp_date(
        obj.get("lastModified"), f"{what}.lastModified"
    )
    gated = _parse_gated(obj.get("gated"), f"{what}.gated")
    card_licenses = _extract_card_licenses(obj, what)
    license_key = _conservative_license_key(card_licenses)
    return RepoMetadata(
        repo_id=f"{repo_type}:{raw_id}",
        repo_type=repo_type,
        sha=sha,
        created_at=created_at,
        last_modified=last_modified,
        card_licenses=card_licenses,
        license_key=license_key,
        gated=gated,
    )


def parse_tree(raw: bytes) -> tuple[TreeFile, ...]:
    """Parse `/api/{kind}s/{owner}/{repo}/tree/{sha}?recursive=true` strictly.

    Directories are skipped and all real repository files are returned sorted
    in ascending byte order by `path`.

    Args:
        raw: Response body bytes.

    Returns:
        Sorted tuple of `TreeFile` entries.

    Raises:
        UpstreamError: If the payload is malformed, has unknown entry types,
            has invalid LFS metadata, or contains duplicate file paths.
    """
    what = "repository tree"
    items = _req_list(_load_json(raw, what), what)
    files: list[TreeFile] = []
    seen_paths: set[str] = set()
    for idx, item in enumerate(items):
        entry = _req_mapping(item, f"{what}[{idx}]")
        entry_type = _req_str(entry.get("type"), f"{what}[{idx}].type")
        if entry_type not in _VALID_TREE_TYPES:
            msg = f"Hugging Face {what}[{idx}].type has unexpected value"
            raise UpstreamError(msg)
        path = _check_file_path(
            _req_str(entry.get("path"), f"{what}[{idx}].path"), f"{what}[{idx}].path"
        )
        if entry_type == "directory":
            continue
        if path in seen_paths:
            msg = f"Hugging Face {what} repeats file path {path!r}"
            raise UpstreamError(msg)
        seen_paths.add(path)
        oid = _req_str(entry.get("oid"), f"{what}[{idx}].oid")
        if _GIT_OID.fullmatch(oid) is None:
            msg = f"Hugging Face {what}[{idx}].oid must be a lowercase hex Git OID"
            raise UpstreamError(msg)
        size = _req_nonneg_int(entry.get("size"), f"{what}[{idx}].size")
        lfs_sha256, lfs_size = _parse_lfs(entry.get("lfs"), f"{what}[{idx}].lfs")
        files.append(
            TreeFile(
                path=path,
                size=size,
                oid=oid,
                lfs_sha256=lfs_sha256,
                lfs_size=lfs_size,
            )
        )
    files.sort(key=lambda entry: entry.path)
    return tuple(files)


def _parse_lfs(value: object, what: str) -> tuple[str | None, int | None]:
    if value is None:
        return None, None
    lfs = _req_mapping(value, what)
    raw_oid = _req_str(lfs.get("oid"), f"{what}.oid")
    if _LFS_SHA256.fullmatch(raw_oid) is None:
        msg = f"Hugging Face {what}.oid must be a 64-character lowercase hex SHA-256"
        raise UpstreamError(msg)
    lfs_size = _req_nonneg_int(lfs.get("size"), f"{what}.size")
    return raw_oid, lfs_size
