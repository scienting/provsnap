# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `licenses` command: inspect a lockfile's licensing section without a store.

Implements the license reporting command of ADR 0004, ADR 0011, and ADR 0030:
reads a lockfile strictly through `read_lock`, summarizes its registry
reference, per-record-set license breakdown, and overall verdict with reason
codes, and always carries the legal disclaimer. It touches neither the network
nor the local store.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from anyio import to_thread

from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.reader import read_lock
from provsnap._engine.inputs import read_lock_file, user_input

__all__ = [
    "LicenseReport",
    "RecordSetLicenseSummary",
    "licenses_run",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetLicenseSummary:
    """License breakdown of one record set named in a lockfile.

    Attributes:
        name: Full record-set name.
        records: Total record count in the record set.
        license_root_sha256: Merkle root over `(_id, _license)` pairs.
        counts: Read-only mapping from license ID to record count, sorted by
            license ID.
    """

    name: str
    records: int
    license_root_sha256: str
    counts: Mapping[str, int]

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LicenseReport:
    """Structured license summary read from a lockfile's `licensing` section.

    Attributes:
        snapshot_id: The lock's `snapshot_id`.
        licensing_id: The lock's `licensing_id`.
        registry_version: Version of the license registry that assessed the lock.
        registry_sha256: Digest string of the registry file's bytes.
        verdict: Overall verdict (`ok`, `ok-with-obligations`, or `blocked`).
        commercial_use: Commercial-use permission (`allowed`, `restricted`, or
            `unknown`).
        share_alike: Share-alike obligation (`not_required`, `required`, or
            `unknown`).
        reason_codes: Sorted reason codes behind the verdict.
        record_sets: Per-record-set license breakdowns, in lock order.
        disclaimer: Legal disclaimer text (ADR 0030).
    """

    snapshot_id: str
    licensing_id: str
    registry_version: str
    registry_sha256: str
    verdict: str
    commercial_use: str
    share_alike: str
    reason_codes: tuple[str, ...]
    record_sets: tuple[RecordSetLicenseSummary, ...]
    disclaimer: str = LEGAL_DISCLAIMER


async def licenses_run(lock: Path) -> LicenseReport:
    """Read and summarize a lockfile's `licensing` section without opening a store.

    Args:
        lock: Path to the lockfile.

    Returns:
        The `LicenseReport` carrying the verdict, per-record-set license
        counts, registry provenance, and disclaimer.

    Raises:
        InputFileRefusedError: If the lockfile cannot be read safely.
        LockError: If the lockfile fails strict `lock-v1` validation.
    """
    with user_input():
        data = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(data))
    record_counts = {rs.name: rs.records for rs in parsed.content.record_sets}
    summaries = tuple(
        RecordSetLicenseSummary(
            name=entry.name,
            records=record_counts[entry.name],
            license_root_sha256=entry.license_root_sha256,
            counts=MappingProxyType(dict(sorted(entry.licenses.items()))),
        )
        for entry in parsed.licensing.record_sets
    )
    verdict = parsed.licensing.verdict
    return LicenseReport(
        snapshot_id=parsed.snapshot_id,
        licensing_id=parsed.licensing_id,
        registry_version=parsed.licensing.registry.version,
        registry_sha256=parsed.licensing.registry.sha256,
        verdict=verdict.verdict.value,
        commercial_use=verdict.commercial_use.value,
        share_alike=verdict.share_alike.value,
        reason_codes=tuple(code.value for code in verdict.reason_codes),
        record_sets=summaries,
        disclaimer=LEGAL_DISCLAIMER,
    )
