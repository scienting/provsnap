# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure parsers for EMBL-EBI ChEMBL status, sources, and checksums (ADR 0099)."""

import datetime as dt
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from provsnap._core.errors import DataError, UpstreamError
from provsnap._core.json_text import check_text_depth

__all__ = [
    "KNOWN_RELEASES",
    "ChemblStatus",
    "parse_checksums",
    "parse_sources_json",
    "parse_status_json",
]

_VERSION_RE: Final = re.compile(r"ChEMBL_([1-9][0-9]*)$", re.ASCII)
_SHA256_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$", re.ASCII)
_ISO_DATE_LEN: Final = 10
_DMY_PARTS: Final = 3
_CHECKSUM_PARTS: Final = 2

# Historical ChEMBL releases with official EMBL-EBI release dates.
# Using this table plus live `status.json` resolves both `release` and `as_of`
# without scraping directory listings on `ftp.ebi.ac.uk` (ADR 0061).
KNOWN_RELEASES: Final[tuple[tuple[str, str], ...]] = (
    ("24", "2018-05-01"),
    ("25", "2019-03-01"),
    ("26", "2020-03-01"),
    ("27", "2020-05-01"),
    ("28", "2021-01-01"),
    ("29", "2021-07-01"),
    ("30", "2022-02-01"),
    ("31", "2022-07-01"),
    ("32", "2023-03-01"),
    ("33", "2023-05-01"),
    ("34", "2024-03-01"),
    ("35", "2024-12-01"),
    ("36", "2025-07-01"),
    ("37", "2026-05-29"),
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChemblStatus:
    """Latest ChEMBL database release parsed from `status.json`."""

    release: str
    release_date: str
    raw_version: str


def _load_json_object(raw: bytes, what: str) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        msg = f"ChEMBL {what} response is not valid UTF-8"
        raise UpstreamError(msg) from None
    try:
        check_text_depth(text)
        parsed = json.loads(text)
    except (DataError, json.JSONDecodeError):
        msg = f"ChEMBL {what} response is not valid JSON"
        raise UpstreamError(msg) from None
    if not isinstance(parsed, dict) or not all(type(k) is str for k in parsed):
        msg = f"ChEMBL {what} response must be a JSON object"
        raise UpstreamError(msg)
    return {str(k): v for k, v in parsed.items()}


def _parse_release_date(value: object) -> str:
    if type(value) is not str or not value.strip():
        msg = "ChEMBL status.json lacks a valid chembl_release_date"
        raise UpstreamError(msg)
    text = value.strip()
    if len(text) >= _ISO_DATE_LEN:
        head = text[:_ISO_DATE_LEN]
        try:
            return dt.date.fromisoformat(head).isoformat()
        except ValueError:
            pass
    parts = text.split("-")
    if len(parts) == _DMY_PARTS and all(p.isdigit() for p in parts):
        try:
            return dt.date(int(parts[2]), int(parts[1]), int(parts[0])).isoformat()
        except ValueError:
            pass
    msg = f"ChEMBL status.json holds an unparseable release date: {text!r}"
    raise UpstreamError(msg)


def parse_status_json(raw: bytes) -> ChemblStatus:
    """Parse `/chembl/api/data/status.json` into `ChemblStatus`.

    Args:
        raw: Response body bytes.

    Returns:
        Parsed `ChemblStatus`.

    Raises:
        UpstreamError: If `chembl_db_version` or `chembl_release_date` is missing
            or invalid.
    """
    obj = _load_json_object(raw, "status")
    version_raw = obj.get("chembl_db_version")
    if type(version_raw) is not str:
        msg = "ChEMBL status.json lacks string chembl_db_version"
        raise UpstreamError(msg)
    match = _VERSION_RE.match(version_raw.strip())
    if match is None:
        msg = f"ChEMBL status.json holds unexpected version format: {version_raw!r}"
        raise UpstreamError(msg)
    release = match.group(1)
    release_date = _parse_release_date(obj.get("chembl_release_date"))
    return ChemblStatus(
        release=release,
        release_date=release_date,
        raw_version=version_raw.strip(),
    )


def parse_sources_json(raw: bytes) -> tuple[str, ...]:
    """Parse `/chembl/api/data/source.json` into sorted canonical `src_id` strings.

    Args:
        raw: Response body bytes.

    Returns:
        Sorted tuple of unique canonical decimal `src_id` strings.

    Raises:
        UpstreamError: If the payload lacks a `sources` array or holds invalid
            `src_id` entries.
    """
    obj = _load_json_object(raw, "sources")
    items = obj.get("sources")
    if not isinstance(items, list):
        msg = "ChEMBL source.json lacks a sources array"
        raise UpstreamError(msg)
    src_ids: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            msg = "ChEMBL source.json holds a non-object source entry"
            raise UpstreamError(msg)
        raw_id = item.get("src_id")
        if type(raw_id) is int and raw_id >= 0:
            src_ids.add(str(raw_id))
        elif type(raw_id) is str and raw_id.isascii() and raw_id.isdigit():
            src_ids.add(raw_id.lstrip("0") or "0")
        else:
            msg = "ChEMBL source.json holds an invalid src_id"
            raise UpstreamError(msg)
    return tuple(sorted(src_ids))


def parse_checksums(raw: bytes) -> dict[str, str]:
    """Parse a ChEMBL release `checksums.txt` into `{filename: "sha256:<hex>"}`.

    Args:
        raw: Response body bytes of `checksums.txt`.

    Returns:
        Mapping from archive filename to lowercase `sha256:<hex>` digest.

    Raises:
        UpstreamError: If the file is not UTF-8 or holds malformed checksum lines.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        msg = "ChEMBL checksums.txt is not valid UTF-8"
        raise UpstreamError(msg) from None
    checksums: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if (
            not checksums
            and len(parts) == _CHECKSUM_PARTS
            and parts[0].lower() == "sha256"
            and parts[1].strip().lower() == "file"
        ):
            continue
        if len(parts) != _CHECKSUM_PARTS or _SHA256_RE.fullmatch(parts[0]) is None:
            msg = "ChEMBL checksums.txt holds a malformed checksum line"
            raise UpstreamError(msg)
        digest_hex = parts[0].lower()
        filename = parts[1].strip().lstrip("*")
        if not filename:
            msg = "ChEMBL checksums.txt holds a line without a filename"
            raise UpstreamError(msg)
        checksums[filename] = f"sha256:{digest_hex}"
    return checksums
