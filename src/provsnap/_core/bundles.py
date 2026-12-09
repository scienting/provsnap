# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure bundle manifest models, archive allowlist, export gate, and index verification.

Implements the pure core of portable bundles and staged sync (ADR 0038,
ADR 0098):

- Strict, frozen models for `bundle.json` (`OmissionEntry`,
  `BundledRecordSet`, and `BundleManifest`).
- Explicit ASCII allowlist validation for archive member names
  (`check_member_name`), rejecting traversal, absolute paths, backslashes,
  `NUL` bytes, and unknown paths before any file is extracted.
- Per-record license export gate (`export_decision`) backed by the license
  registry (ADR 0030): unknown or forbidden redistribution never travels,
  and noncommercial records travel only on explicit opt-in.
- Deterministic `ATTRIBUTION.md` and per-license notice rendering
  (`render_attribution`, `render_license_notice`).
- Canonical JSON Lines serialization and strict verification of full
  record-set indexes (`render_index_lines`, `parse_index_lines`,
  `verify_index_roots`) and row-by-row inclusion plus omission-count
  reconciliation for partial record sets (`verify_partial_rows`).
"""

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Annotated, Final, Literal, Self

from pydantic import Field, ValidationError, model_validator

from provsnap._core.canonical import MAX_INTEGER, canonical_json, misuse
from provsnap._core.diffing import IndexSummary, check_index
from provsnap._core.errors import (
    DataError,
    IntegrityError,
    InternalError,
    ProvsnapError,
)
from provsnap._core.license_ids import is_license_id
from provsnap._core.licensing import Permission, Registry
from provsnap._core.lock import Lock
from provsnap._core.merkle import (
    check_record_license,
    check_record_sha256,
)
from provsnap._core.model import (
    Array,
    Count,
    Digest,
    LicenseId,
    Model,
    One,
    RecordSetName,
    ascending,
    rule_error,
    validation_message,
)
from provsnap._core.reader import parse_lock_text
from provsnap._core.records import check_record_id

__all__ = [
    "BUNDLE_VERSION",
    "LEGAL_DISCLAIMER",
    "MAX_BUNDLE_MEMBERS",
    "MAX_BUNDLE_UNCOMPRESSED_BYTES",
    "BundleManifest",
    "BundleMode",
    "BundledRecordSet",
    "IndexEntry",
    "OmissionEntry",
    "OmissionReason",
    "check_member_name",
    "export_decision",
    "manifest_to_bytes",
    "parse_bundle_manifest",
    "parse_index_lines",
    "render_attribution",
    "render_index_lines",
    "render_license_notice",
    "verify_index_roots",
    "verify_partial_rows",
]

BUNDLE_VERSION: Final = 1
"""The bundle manifest version that this module reads and writes."""

MAX_BUNDLE_MEMBERS: Final = 50_000
"""The maximum number of archive members allowed in one bundle (ADR 0098)."""

MAX_BUNDLE_UNCOMPRESSED_BYTES: Final = 16 * (1 << 30)
"""The default cap on total uncompressed bytes in one bundle, 16 GiB (ADR 0098)."""

LEGAL_DISCLAIMER: Final = (
    "Counsel has not reviewed this reading of the licenses; provsnap reports"
    " license facts and gives no legal advice."
)
"""The disclaimer carried by every attribution report and license notice (ADR 0030)."""

type BundleMode = Literal["complete", "rows_only", "by_reference"]
"""How one record set travels in a bundle."""

type OmissionReason = Literal[
    "unverified",
    "redistribution_forbidden",
    "redistribution_unknown",
    "non_commercial",
    "commercial_use_unknown",
]
"""Why records under a license were omitted by the export gate."""

type IndexEntry = tuple[str, str, str]
"""One row of a record-set index: `(_id, _record_sha256, _license)`."""

_MEMBER_ALLOWLIST = re.compile(
    r"^(?:"
    r"snapshot\.lock"
    r"|bundle\.json"
    r"|ATTRIBUTION\.md"
    r"|LICENSES/[A-Za-z0-9][A-Za-z0-9.+-]{0,127}\.txt"
    r"|tables/[0-9a-f]{64}\.parquet"
    r"|tables/[0-9a-f]{64}\.index\.jsonl"
    r"|blobs/sha256/[0-9a-f]{64}"
    r"|manifests/[0-9a-f]{64}\.jsonl"
    r")$",
    re.ASCII,
)
_INDEX_ROW_LEN: Final = 3


class OmissionEntry(Model):
    """Count of omitted rows under one license and omission reason.

    Attributes:
        license: The license ID of the omitted rows.
        count: Number of omitted rows under this license, at least 1.
        reason: Why the export gate omitted these rows.
    """

    license: LicenseId
    count: Annotated[int, Field(ge=1, le=MAX_INTEGER)]
    reason: OmissionReason


class BundledRecordSet(Model):
    """One record set's packaging summary in `bundle.json`.

    Attributes:
        name: The record set's full name.
        mode: `"complete"`, `"rows_only"`, or `"by_reference"`.
        complete: Whether every row of the record set is bundled.
        total_rows: Total rows pinned by the lock.
        bundled_rows: Rows included in the bundled Parquet table.
        record_set_digest: The lock's record-set digest.
        root_sha256: The lock's data Merkle root.
        license_root_sha256: The lock's license Merkle root.
        omissions: Omitted row counts sorted by license ID.
    """

    name: RecordSetName
    mode: BundleMode
    complete: bool
    total_rows: Count
    bundled_rows: Count
    record_set_digest: Digest
    root_sha256: Digest
    license_root_sha256: Digest
    omissions: Annotated[
        Array[OmissionEntry], ascending(lambda item: item.license, "by license")
    ] = ()

    @model_validator(mode="after")
    def _counts_and_mode_agree(self) -> Self:
        omitted = sum(entry.count for entry in self.omissions)
        if self.bundled_rows + omitted != self.total_rows:
            msg = "bundled_rows plus omitted counts must equal total_rows"
            raise rule_error(msg)
        if self.mode == "complete":
            if not self.complete or self.bundled_rows != self.total_rows:
                msg = "a complete record set must have complete=true and no omissions"
                raise rule_error(msg)
        elif self.mode == "rows_only":
            if self.complete or not 0 < self.bundled_rows < self.total_rows:
                msg = (
                    "a rows_only record set must have complete=false and"
                    " 0 < bundled_rows < total_rows"
                )
                raise rule_error(msg)
        elif self.complete or self.bundled_rows != 0 or self.total_rows == 0:
            msg = (
                "a by_reference record set must have complete=false,"
                " bundled_rows=0, and total_rows > 0"
            )
            raise rule_error(msg)
        return self


class BundleManifest(Model):
    """The `bundle.json` manifest of a portable bundle (ADR 0038, ADR 0098).

    Attributes:
        bundle_version: The bundle manifest format version, `1`.
        snapshot_id: The bundled lock's `snapshot_id`.
        licensing_id: The bundled lock's `licensing_id`.
        record_sets: Every record set of the lock, sorted by name.
        blobs: Sorted `raw_sha256` digests of raw blobs carried in the bundle.
    """

    bundle_version: One
    snapshot_id: Digest
    licensing_id: Digest
    record_sets: Annotated[
        Array[BundledRecordSet], ascending(lambda item: item.name, "by name")
    ]
    blobs: Annotated[Array[Digest], ascending()] = ()


def check_member_name(name: str) -> str:
    """Validate an archive member name against the strict bundle allowlist.

    Rejects traversal components (`..`), leading slashes, backslashes, `NUL`
    bytes, and any path that does not match the fixed bundle layout grammar
    (ADR 0098).

    Args:
        name: The archive member name as stored in the zip central directory.

    Returns:
        `name`, unchanged, when it matches the allowlist.

    Raises:
        InternalError: If `name` is not a string.
        IntegrityError: If `name` contains forbidden path constructs or does
            not match the bundle allowlist.
    """
    if type(name) is not str:
        raise misuse(name, "a bundle member name as a string")
    if "\x00" in name:
        msg = "bundle member name contains a NUL byte"
        raise IntegrityError(msg)
    if "\\" in name:
        msg = "bundle member name contains a backslash"
        raise IntegrityError(msg)
    if name.startswith("/"):
        msg = "bundle member name must not be absolute"
        raise IntegrityError(msg)
    if ".." in name.split("/"):
        msg = "bundle member name contains a parent-directory traversal component"
        raise IntegrityError(msg)
    if _MEMBER_ALLOWLIST.fullmatch(name) is None:
        msg = f"bundle member name {name!r} is not in the bundle allowlist"
        raise IntegrityError(msg)
    return name


_REDIST_DENIED: Final[dict[Permission, OmissionReason]] = {
    Permission.FORBIDDEN: "redistribution_forbidden",
    Permission.UNKNOWN: "redistribution_unknown",
}
_COMM_RESTRICTED: Final[dict[Permission, OmissionReason]] = {
    Permission.FORBIDDEN: "non_commercial",
    Permission.UNKNOWN: "commercial_use_unknown",
}


def export_decision(
    registry: Registry, license_id: str, *, allow_noncommercial: bool = False
) -> tuple[bool, OmissionReason | None]:
    """Decide whether a record under `license_id` may travel in a bundle.

    Applies the export gate of ADR 0030 and ADR 0038:

    - Reserved IDs (`unverified`, `conflict`) and licenses absent from the
      registry never travel (`"unverified"`).
    - Licenses whose `redistribution` is `"forbidden"` or `"unknown"` never
      travel.
    - Licenses whose `redistribution` is `"allowed"` and whose
      `commercial_use` is `"forbidden"` or `"unknown"` travel only when
      `allow_noncommercial` is `True`.
    - Licenses whose `redistribution` and `commercial_use` are both
      `"allowed"` always travel.

    Args:
        registry: The loaded license registry.
        license_id: The record's `_license` value.
        allow_noncommercial: Whether the caller opted in to include
            noncommercial records for a noncommercial deposit.

    Returns:
        `(True, None)` when the record may travel, or `(False, reason)` when
        the export gate omits it.

    Raises:
        InternalError: If `registry` is not a `Registry`,
            `allow_noncommercial` is not a `bool`, or `license_id` is not a
            valid license ID.
    """
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")
    if type(allow_noncommercial) is not bool:
        raise misuse(allow_noncommercial, "a bool for allow_noncommercial")
    if not is_license_id(license_id):
        msg = f"{license_id!r} is not a license ID"
        raise InternalError(msg)
    facts = registry.facts(license_id)
    if facts is None:
        return False, "unverified"
    denied = _REDIST_DENIED.get(facts.redistribution)
    if denied is not None:
        return False, denied
    restricted = _COMM_RESTRICTED.get(facts.commercial_use)
    if restricted is not None and not allow_noncommercial:
        return False, restricted
    return True, None


def manifest_to_bytes(manifest: BundleManifest) -> bytes:
    """Serialize a `BundleManifest` to canonical JSON bytes with a trailing newline.

    Args:
        manifest: The manifest model.

    Returns:
        UTF-8 canonical JSON followed by a single linefeed.

    Raises:
        InternalError: If `manifest` is not a `BundleManifest`.
    """
    if type(manifest) is not BundleManifest:
        raise misuse(manifest, "a BundleManifest")
    return canonical_json(manifest.model_dump(mode="json")) + b"\n"


def parse_bundle_manifest(data: bytes) -> BundleManifest:
    """Strictly parse and validate `bundle.json` bytes.

    Args:
        data: Raw bytes of `bundle.json`.

    Returns:
        The validated `BundleManifest`.

    Raises:
        InternalError: If `data` is not `bytes`.
        IntegrityError: If `data` is not valid strict JSON or breaks any rule
            of `BundleManifest`.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes for bundle.json")
    try:
        value = parse_lock_text(data)
    except ProvsnapError as error:
        msg = f"bundle.json is not valid strict JSON: {error.code}"
        raise IntegrityError(msg) from None
    try:
        return BundleManifest.model_validate(value)
    except ValidationError as error:
        problem = validation_message(error, "bundle.json", inside=True)
        msg = f"bundle.json is invalid: {problem}"
        raise IntegrityError(msg) from None


def render_index_lines(entries: Iterable[IndexEntry]) -> bytes:
    r"""Serialize sorted index entries to canonical JSON Lines bytes.

    Each line is `canonical_json([_id, _record_sha256, _license]) + b"\n"`.
    Entries must arrive in strictly ascending `_id` byte order.

    Args:
        entries: Sorted `(_id, _record_sha256, _license)` triples.

    Returns:
        UTF-8 JSON Lines bytes (empty `b""` when there are zero entries).

    Raises:
        InternalError: If an entry is not a triple, breaks its field rules,
            or is out of strictly ascending `_id` order.
    """
    lines: list[bytes] = []
    previous = ""
    for entry in entries:
        if type(entry) is not tuple or len(entry) != _INDEX_ROW_LEN:
            raise misuse(entry, "an index entry as a triple")
        try:
            record_id = check_record_id(entry[0])
            record_hash = check_record_sha256(record_id, entry[1])
            license_id = check_record_license(record_id, entry[2])
        except DataError as error:
            msg = f"index entry breaks lock rules: {error}"
            raise InternalError(msg) from error
        if record_id <= previous:
            msg = (
                f"index entries must be strictly ascending by _id:"
                f" {record_id} follows {previous}"
            )
            raise InternalError(msg)
        previous = record_id
        lines.append(canonical_json([record_id, record_hash, license_id]) + b"\n")
    return b"".join(lines)


def parse_index_lines(data: bytes) -> tuple[IndexEntry, ...]:
    """Strictly parse a bundled `tables/<digest>.index.jsonl` file.

    Checks trailing linefeed, strict JSON parsing, exact canonical form,
    field grammars, and strictly ascending `_id` byte order.

    Args:
        data: Raw bytes of the `.index.jsonl` member.

    Returns:
        The parsed `(_id, _record_sha256, _license)` entries in order.

    Raises:
        InternalError: If `data` is not `bytes`.
        IntegrityError: If any line is malformed, non-canonical, unsorted,
            or has a duplicate `_id`.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes for an index file")
    if not data:
        return ()
    if not data.endswith(b"\n"):
        msg = "bundled index does not end with a linefeed"
        raise IntegrityError(msg)
    entries: list[IndexEntry] = []
    previous = ""
    for line_no, raw_line in enumerate(data.split(b"\n")[:-1], start=1):
        try:
            parsed = parse_lock_text(raw_line)
        except ProvsnapError as error:
            msg = f"bundled index line {line_no} is not valid JSON: {error.code}"
            raise IntegrityError(msg) from None
        if canonical_json(parsed) != raw_line:
            msg = f"bundled index line {line_no} is not in canonical JSON form"
            raise IntegrityError(msg)
        if type(parsed) is not list or len(parsed) != _INDEX_ROW_LEN:
            msg = f"bundled index line {line_no} is not a 3-element array"
            raise IntegrityError(msg)
        try:
            record_id = check_record_id(parsed[0])
            record_hash = check_record_sha256(record_id, parsed[1])
            license_id = check_record_license(record_id, parsed[2])
        except DataError as error:
            msg = f"bundled index line {line_no} is invalid: {error.code}"
            raise IntegrityError(msg) from None
        if record_id <= previous:
            msg = f"bundled index line {line_no} is not strictly ascending by _id"
            raise IntegrityError(msg)
        previous = record_id
        entries.append((record_id, record_hash, license_id))
    return tuple(entries)


def verify_index_roots(
    entries: Iterable[IndexEntry],
    *,
    expected_records: int,
    expected_root: str,
    expected_license_root: str,
) -> IndexSummary:
    """Recompute both Merkle roots from an index and check against the lock.

    Args:
        entries: Sorted `(_id, _record_sha256, _license)` entries.
        expected_records: Record count pinned by the lock.
        expected_root: Data Merkle root (`root_sha256`) pinned by the lock.
        expected_license_root: License Merkle root (`license_root_sha256`)
            pinned by the lock.

    Returns:
        The verified `IndexSummary`.

    Raises:
        IntegrityError: If the index rows are malformed, unsorted, duplicated,
            or disagree with the lock's count, data root, or license root.
    """
    expected = IndexSummary(
        records=expected_records,
        root_sha256=expected_root,
        license_root_sha256=expected_license_root,
    )
    try:
        return check_index(entries, expected)
    except DataError as error:
        msg = f"bundled index failed root verification: {error.code}"
        raise IntegrityError(msg) from None


def _build_index_map(index_entries: Sequence[IndexEntry]) -> dict[str, tuple[str, str]]:
    index_map: dict[str, tuple[str, str]] = {}
    for record_id, record_hash, license_id in index_entries:
        if record_id in index_map:
            msg = f"duplicate _id {record_id} in verified index"
            raise IntegrityError(msg)
        index_map[record_id] = (record_hash, license_id)
    return index_map


def _declared_omissions_map(omissions: Sequence[OmissionEntry]) -> dict[str, int]:
    declared: dict[str, int] = {}
    for entry in omissions:
        if entry.license in declared:
            msg = f"duplicate omission entry for license {entry.license}"
            raise IntegrityError(msg)
        declared[entry.license] = entry.count
    return declared


def verify_partial_rows(
    index_entries: Sequence[IndexEntry],
    bundled_ids_and_hashes: Sequence[tuple[str, str, str]],
    omissions: Sequence[OmissionEntry],
) -> None:
    """Verify bundled rows against a full index and reconcile omission counts.

    Proves three properties required by ADR 0038:

    1. Every bundled row's `(_id, _record_sha256, _license)` is an exact
       member of `index_entries` (catches fabricated or altered rows).
    2. No bundled `_id` appears twice (catches duplicate rows).
    3. The rows in `index_entries` that are not bundled match `omissions`
       count-for-count by license ID (catches uncounted dropped rows or
       forged omission totals).

    Args:
        index_entries: Full verified index entries of the record set.
        bundled_ids_and_hashes: `(_id, _record_sha256, _license)` triples read
            from the staged partial Parquet table (empty for `by_reference`).
        omissions: Declared `OmissionEntry` items from `bundle.json`.

    Raises:
        IntegrityError: If any row is fabricated, altered, duplicated, or if
            omitted rows do not match `omissions` exactly by license.
    """
    index_map = _build_index_map(index_entries)
    seen: set[str] = set()
    for record_id, record_hash, license_id in bundled_ids_and_hashes:
        if record_id in seen:
            msg = f"bundled partial table repeats _id {record_id}"
            raise IntegrityError(msg)
        seen.add(record_id)
        expected = index_map.get(record_id)
        if expected is None:
            msg = f"bundled partial table contains fabricated _id {record_id}"
            raise IntegrityError(msg)
        if expected != (record_hash, license_id):
            msg = (
                f"bundled partial table row {record_id} does not match the"
                " verified index"
            )
            raise IntegrityError(msg)

    actual_omitted = Counter(
        license_id
        for record_id, _, license_id in index_entries
        if record_id not in seen
    )
    declared_omitted = _declared_omissions_map(omissions)
    if dict(actual_omitted) != declared_omitted:
        msg = (
            "bundled partial omissions do not reconcile with the full index:"
            f" actual {dict(sorted(actual_omitted.items()))},"
            f" declared {dict(sorted(declared_omitted.items()))}"
        )
        raise IntegrityError(msg)


def render_attribution(lock: Lock, manifest: BundleManifest, registry: Registry) -> str:
    """Generate a deterministic `ATTRIBUTION.md` for a portable bundle.

    Args:
        lock: The snapshot lockfile.
        manifest: The bundle manifest.
        registry: The license registry used during bundling.

    Returns:
        Markdown text listing the snapshot ID, licensing ID, legal disclaimer,
        sources, record-set modes and omissions, and license details.

    Raises:
        InternalError: If an argument has the wrong type.
    """
    if type(lock) is not Lock:
        raise misuse(lock, "a Lock")
    if type(manifest) is not BundleManifest:
        raise misuse(manifest, "a BundleManifest")
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")

    lines: list[str] = [
        "# Attribution and License Notice",
        "",
        f"> {LEGAL_DISCLAIMER}",
        "",
        "## Snapshot",
        "",
        f"- Recipe: `{lock.content.name}` version `{lock.content.version}`",
        f"- Snapshot ID: `{manifest.snapshot_id}`",
        f"- Licensing ID: `{manifest.licensing_id}`",
        f"- License registry version: `{registry.version}`",
        f"- License verdict: `{lock.licensing.verdict.verdict}`",
        "",
        "## Sources",
        "",
    ]
    if lock.content.sources:
        lines.extend(f"- `{source.id}`" for source in lock.content.sources)
    else:
        lines.extend(
            f"- Derived from parent `{parent}`" for parent in lock.content.parents
        )

    lines.extend(["", "## Record Sets", ""])
    for rs in manifest.record_sets:
        status = "complete" if rs.complete else f"partial ({rs.mode})"
        lines.append(
            f"- `{rs.name}`: {status}, {rs.bundled_rows} of {rs.total_rows} rows"
        )
        lines.extend(
            f"  - Omitted {omission.count} row(s) under `{omission.license}`"
            f" ({omission.reason})"
            for omission in rs.omissions
        )

    lines.extend(["", "## Licenses", ""])
    all_licenses = sorted(lock.licensing.license_ids())
    if not all_licenses:
        lines.append("- None (zero records in snapshot)")
    else:
        for license_id in all_licenses:
            facts = registry.facts(license_id)
            if facts is None:
                lines.append(
                    f"- `{license_id}`: unverified (redistribution not permitted)"
                )
            else:
                lines.append(
                    f"- `{license_id}`: redistribution={facts.redistribution},"
                    f" commercial_use={facts.commercial_use},"
                    f" share_alike={facts.share_alike},"
                    f" attribution={facts.attribution}"
                )
    lines.append("")
    return "\n".join(lines)


def render_license_notice(license_id: str, registry: Registry) -> str:
    """Generate a deterministic `LICENSES/<license_id>.txt` summary file.

    Args:
        license_id: The license ID.
        registry: The license registry.

    Returns:
        Plain-text summary of the license facts, cited provider statement URLs
        from the registry, and the legal disclaimer.

    Raises:
        InternalError: If `registry` is not a `Registry` or `license_id` is
            not a valid license ID.
    """
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")
    if not is_license_id(license_id):
        msg = f"{license_id!r} is not a license ID"
        raise InternalError(msg)
    facts = registry.facts(license_id)
    lines = [
        f"License: {license_id}",
        f"Registry version: {registry.version}",
        "",
    ]
    if facts is None:
        lines.append("Status: unverified")
    else:
        lines.extend(
            [
                f"Redistribution: {facts.redistribution}",
                f"Commercial use: {facts.commercial_use}",
                f"Share-alike: {facts.share_alike}",
                f"Attribution: {facts.attribution}",
            ]
        )
    urls = sorted(
        {
            rule.statement_url
            for rule in registry.rules.values()
            if rule.license == license_id
        }
    )
    if urls:
        lines.extend(["", "Cited provider statements:"])
        lines.extend(f"- {url}" for url in urls)
    lines.extend(["", LEGAL_DISCLAIMER, ""])
    return "\n".join(lines)
