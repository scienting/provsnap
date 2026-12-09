# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for `provsnap._core.bundles` targeting 100% branch coverage."""

import pytest
from exact_errors import untyped
from pydantic import ValidationError

from provsnap._core.bundles import (
    LEGAL_DISCLAIMER,
    BundledRecordSet,
    BundleManifest,
    OmissionEntry,
    check_member_name,
    export_decision,
    manifest_to_bytes,
    parse_bundle_manifest,
    parse_index_lines,
    render_attribution,
    render_index_lines,
    render_license_notice,
    verify_index_roots,
    verify_partial_rows,
)
from provsnap._core.canonical import JsonValue, canonical_json, digest
from provsnap._core.errors import IntegrityError, InternalError
from provsnap._core.licensing import CONFLICT, UNVERIFIED, Registry, load_registry
from provsnap._core.lock import Lock
from provsnap._core.merkle import data_root, license_root, record_set_digest
from provsnap._core.reader import read_lock

HEX64 = "a" * 64
DIGEST_A = f"sha256:{HEX64}"
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
EMPTY_DIGEST = digest(b"")


def _registry() -> Registry:
    return load_registry(
        {
            "version": "1",
            "share_alike_compatible": [],
            "record_sets": {"demo.items": {"columns": []}},
            "licenses": {
                "CC0-1.0": {
                    "redistribution": "allowed",
                    "commercial_use": "allowed",
                    "share_alike": "not_required",
                    "attribution": "not_required",
                },
                "CC-BY-NC-4.0": {
                    "redistribution": "allowed",
                    "commercial_use": "forbidden",
                    "share_alike": "not_required",
                    "attribution": "required",
                },
                "LicenseRef-comm-unknown": {
                    "redistribution": "allowed",
                    "commercial_use": "unknown",
                    "share_alike": "not_required",
                    "attribution": "not_required",
                },
                "LicenseRef-no-redist": {
                    "redistribution": "forbidden",
                    "commercial_use": "allowed",
                    "share_alike": "not_required",
                    "attribution": "not_required",
                },
                "LicenseRef-redist-unknown": {
                    "redistribution": "unknown",
                    "commercial_use": "allowed",
                    "share_alike": "not_required",
                    "attribution": "not_required",
                },
            },
            "rules": {
                "demo.items.cc0": {
                    "record_set": "demo.items",
                    "match": {},
                    "license": "CC0-1.0",
                    "statement_url": "https://example.org/cc0",
                    "checked_on": "2026-12-08",
                }
            },
        }
    )


def _sample_lock(*, derived: bool = False, empty: bool = False) -> Lock:
    entries = (
        []
        if empty
        else [
            ("demo:1", DIGEST_A, "CC0-1.0"),
            ("demo:2", DIGEST_B, UNVERIFIED),
        ]
    )
    d_root = data_root([(r[0], r[1]) for r in entries])
    l_root = license_root([(r[0], r[2]) for r in entries])
    content: dict[str, JsonValue]
    if derived:
        content = {
            "name": "derived",
            "version": "1",
            "parents": [DIGEST_C],
            "sources": [],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "demo.items",
                    "tier": "exact",
                    "records": 0,
                    "schema_sha256": DIGEST_A,
                    "root_sha256": d_root,
                    "inputs": "listed",
                    "derived_from": [{"kind": "record_set", "digest": DIGEST_C}],
                    "transform": {
                        "id": "provsnap.window",
                        "version": 1,
                        "params": {
                            "role": "date.public",
                            "since": "2025-01-01",
                            "before": None,
                        },
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": {"imprecise": 0, "undated": 0},
                }
            ],
        }
    else:
        content = {
            "name": "demo",
            "version": "1",
            "parents": [],
            "sources": [
                {
                    "id": "fixture",
                    "pin": {"kind": "release", "as_of": None, "release": "2026.1"},
                    "select": {
                        "ids": ["a001"],
                        "missing": [],
                        "record_sets": ["items"],
                        "window": None,
                        "options": {},
                    },
                }
            ],
            "artifacts": [],
            "record_sets": [
                {
                    "name": "fixture.items",
                    "tier": "exact",
                    "records": len(entries),
                    "schema_sha256": DIGEST_A,
                    "root_sha256": d_root,
                    "inputs": "observed",
                    "derived_from": [],
                    "transform": {
                        "id": "fixture.items",
                        "version": 1,
                        "params": {},
                        "seed": None,
                        "tools": [],
                    },
                    "recompute": "exact",
                    "excluded": None,
                }
            ],
        }
    rs_name = "demo.items" if derived else "fixture.items"
    licensing: dict[str, JsonValue] = {
        "registry": {"version": "1", "sha256": DIGEST_A},
        "record_sets": [
            {
                "name": rs_name,
                "license_root_sha256": l_root,
                "licenses": {} if empty else {"CC0-1.0": 1, UNVERIFIED: 1},
            }
        ],
        "verdict": (
            {
                "verdict": "ok",
                "commercial_use": "allowed",
                "share_alike": "not_required",
                "reason_codes": [],
            }
            if empty
            else {
                "verdict": "blocked",
                "commercial_use": "unknown",
                "share_alike": "unknown",
                "reason_codes": ["unverified"],
            }
        ),
    }
    context: dict[str, JsonValue] = {
        "created_at": "2026-12-08T00:00:00Z",
        "tool": {"name": "provsnap", "version": "0.1.0"},
        "adapters": [],
        "environment": {
            "python": "3.14.0",
            "pyarrow": "26.0.0",
            "sqlite": "3.46.0",
            "platform": "linux-64",
        },
        "retrievals": [],
        "retrieval_manifest": None,
    }
    doc: dict[str, JsonValue] = {
        "lock_version": 1,
        "snapshot_id": digest(canonical_json(content)),
        "licensing_id": digest(canonical_json(licensing)),
        "content": content,
        "licensing": licensing,
        "context": context,
    }
    return read_lock(canonical_json(doc))


@pytest.mark.parametrize(
    "name",
    [
        "snapshot.lock",
        "bundle.json",
        "ATTRIBUTION.md",
        "LICENSES/CC0-1.0.txt",
        f"LICENSES/{UNVERIFIED}.txt",
        f"tables/{HEX64}.parquet",
        f"tables/{HEX64}.index.jsonl",
        f"blobs/sha256/{HEX64}",
        f"manifests/{HEX64}.jsonl",
    ],
)
def test_check_member_name_accepts_allowlisted_paths(name: str) -> None:
    """Every documented bundle layout member passes unchanged."""
    assert check_member_name(name) == name


@pytest.mark.parametrize(
    ("name", "match"),
    [
        ("snapshot.lock\x00.txt", "NUL"),
        ("tables\\" + HEX64 + ".parquet", "backslash"),
        ("/snapshot.lock", "absolute"),
        ("../snapshot.lock", "parent-directory"),
        ("tables/../evil.parquet", "parent-directory"),
        ("evil.txt", "allowlist"),
        ("tables/nothex.parquet", "allowlist"),
        (f"tables/{'A' * 64}.parquet", "allowlist"),
        ("LICENSES/bad space.txt", "allowlist"),
        ("snapshot.lock\n", "allowlist"),
    ],
)
def test_check_member_name_rejects_hostile_and_unknown_paths(
    name: str, match: str
) -> None:
    """Zip Slip vectors, control characters, and unknown members fail."""
    with pytest.raises(IntegrityError, match=match):
        check_member_name(name)


def test_check_member_name_rejects_non_string() -> None:
    """Passing a non-string is caller misuse (`InternalError`)."""
    with pytest.raises(InternalError):
        check_member_name(untyped(123))


def test_export_decision_covers_all_permission_states() -> None:
    """Every permission state, reserved ID, and opt-in branch is enforced."""
    reg = _registry()
    assert export_decision(reg, "CC0-1.0") == (True, None)
    assert export_decision(reg, UNVERIFIED) == (False, "unverified")
    assert export_decision(reg, CONFLICT) == (False, "unverified")
    assert export_decision(reg, "MIT") == (False, "unverified")
    assert export_decision(reg, "LicenseRef-no-redist") == (
        False,
        "redistribution_forbidden",
    )
    assert export_decision(reg, "LicenseRef-no-redist", allow_noncommercial=True) == (
        False,
        "redistribution_forbidden",
    )
    assert export_decision(reg, "LicenseRef-redist-unknown") == (
        False,
        "redistribution_unknown",
    )
    assert export_decision(
        reg, "LicenseRef-redist-unknown", allow_noncommercial=True
    ) == (False, "redistribution_unknown")
    assert export_decision(reg, "CC-BY-NC-4.0") == (False, "non_commercial")
    assert export_decision(reg, "CC-BY-NC-4.0", allow_noncommercial=True) == (
        True,
        None,
    )
    assert export_decision(reg, "LicenseRef-comm-unknown") == (
        False,
        "commercial_use_unknown",
    )
    assert export_decision(
        reg, "LicenseRef-comm-unknown", allow_noncommercial=True
    ) == (True, None)


def test_export_decision_misuse_checks() -> None:
    """Invalid argument types or license IDs raise `InternalError`."""
    reg = _registry()
    with pytest.raises(InternalError):
        export_decision(untyped({}), "CC0-1.0")
    with pytest.raises(InternalError):
        export_decision(reg, "CC0-1.0", allow_noncommercial=untyped(1))
    with pytest.raises(InternalError):
        export_decision(reg, "not a license!")


def test_bundled_record_set_validation_rules() -> None:
    """Mode, completeness, counts, and omissions must be mutually consistent."""
    rs_digest = record_set_digest(DIGEST_A, DIGEST_B, DIGEST_C)
    # Valid complete (including zero rows)
    complete_rs = BundledRecordSet(
        name="demo.items",
        mode="complete",
        complete=True,
        total_rows=2,
        bundled_rows=2,
        record_set_digest=rs_digest,
        root_sha256=DIGEST_A,
        license_root_sha256=DIGEST_C,
    )
    assert complete_rs.complete is True
    empty_rs = BundledRecordSet(
        name="demo.items",
        mode="complete",
        complete=True,
        total_rows=0,
        bundled_rows=0,
        record_set_digest=rs_digest,
        root_sha256=EMPTY_DIGEST,
        license_root_sha256=EMPTY_DIGEST,
    )
    assert empty_rs.total_rows == 0

    # Valid rows_only and by_reference
    om = (OmissionEntry(license="CC-BY-NC-4.0", count=1, reason="non_commercial"),)
    partial_rs = BundledRecordSet(
        name="demo.items",
        mode="rows_only",
        complete=False,
        total_rows=2,
        bundled_rows=1,
        record_set_digest=rs_digest,
        root_sha256=DIGEST_A,
        license_root_sha256=DIGEST_C,
        omissions=om,
    )
    assert not partial_rs.complete
    ref_rs = BundledRecordSet(
        name="demo.items",
        mode="by_reference",
        complete=False,
        total_rows=1,
        bundled_rows=0,
        record_set_digest=rs_digest,
        root_sha256=DIGEST_A,
        license_root_sha256=DIGEST_C,
        omissions=om,
    )
    assert ref_rs.bundled_rows == 0

    # Invalid count sum
    with pytest.raises(ValidationError, match="bundled_rows plus omitted"):
        BundledRecordSet(
            name="demo.items",
            mode="complete",
            complete=True,
            total_rows=2,
            bundled_rows=1,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
        )

    # Complete with complete=False
    with pytest.raises(ValidationError, match="complete=true"):
        BundledRecordSet(
            name="demo.items",
            mode="complete",
            complete=False,
            total_rows=2,
            bundled_rows=2,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
        )

    # Reject complete mode with omissions (`bundled_rows != total_rows`)
    with pytest.raises(ValidationError, match="complete=true"):
        BundledRecordSet(
            name="demo.items",
            mode="complete",
            complete=True,
            total_rows=2,
            bundled_rows=1,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
            omissions=om,
        )

    # Reject `rows_only` with `complete=True` or `bundled_rows=0`
    with pytest.raises(ValidationError, match="rows_only"):
        BundledRecordSet(
            name="demo.items",
            mode="rows_only",
            complete=True,
            total_rows=2,
            bundled_rows=1,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
            omissions=om,
        )
    with pytest.raises(ValidationError, match="rows_only"):
        BundledRecordSet(
            name="demo.items",
            mode="rows_only",
            complete=False,
            total_rows=1,
            bundled_rows=0,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
            omissions=om,
        )

    # Reject `by_reference` when complete, nonempty, or zero-row.
    with pytest.raises(ValidationError, match="by_reference"):
        BundledRecordSet(
            name="demo.items",
            mode="by_reference",
            complete=True,
            total_rows=1,
            bundled_rows=0,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
            omissions=om,
        )
    with pytest.raises(ValidationError, match="by_reference"):
        BundledRecordSet(
            name="demo.items",
            mode="by_reference",
            complete=False,
            total_rows=2,
            bundled_rows=1,
            record_set_digest=rs_digest,
            root_sha256=DIGEST_A,
            license_root_sha256=DIGEST_C,
            omissions=om,
        )
    with pytest.raises(ValidationError, match="by_reference"):
        BundledRecordSet(
            name="demo.items",
            mode="by_reference",
            complete=False,
            total_rows=0,
            bundled_rows=0,
            record_set_digest=rs_digest,
            root_sha256=EMPTY_DIGEST,
            license_root_sha256=EMPTY_DIGEST,
        )


def test_manifest_serialization_and_strict_parsing() -> None:
    """`manifest_to_bytes` and `parse_bundle_manifest` round-trip and reject errors."""
    manifest = BundleManifest(
        bundle_version=1,
        snapshot_id=DIGEST_A,
        licensing_id=DIGEST_B,
        record_sets=(),
        blobs=(DIGEST_C,),
    )
    raw = manifest_to_bytes(manifest)
    assert raw.endswith(b"\n")
    assert parse_bundle_manifest(raw) == manifest

    with pytest.raises(InternalError):
        manifest_to_bytes(untyped({}))
    with pytest.raises(InternalError):
        parse_bundle_manifest(untyped("not bytes"))
    with pytest.raises(IntegrityError, match="strict JSON"):
        parse_bundle_manifest(b"{bad json")
    with pytest.raises(IntegrityError, match="invalid"):
        parse_bundle_manifest(b'{"bundle_version": 2}\n')


def test_index_lines_round_trip_and_rejection() -> None:
    """`render_index_lines`, `parse_index_lines`, and `verify_index_roots` checks."""
    assert render_index_lines([]) == b""
    assert parse_index_lines(b"") == ()

    entries = [
        ("demo:1", DIGEST_A, "CC0-1.0"),
        ("demo:2", DIGEST_B, UNVERIFIED),
    ]
    raw = render_index_lines(entries)
    parsed = parse_index_lines(raw)
    assert parsed == tuple(entries)

    d_root = data_root([(e[0], e[1]) for e in entries])
    l_root = license_root([(e[0], e[2]) for e in entries])
    summary = verify_index_roots(
        parsed,
        expected_records=2,
        expected_root=d_root,
        expected_license_root=l_root,
    )
    assert summary.records == 2

    # Root mismatch and malformed entries
    with pytest.raises(IntegrityError):
        verify_index_roots(
            parsed,
            expected_records=2,
            expected_root=DIGEST_C,
            expected_license_root=l_root,
        )
    with pytest.raises(IntegrityError, match="root verification"):
        verify_index_roots(
            [("demo:2", DIGEST_B, UNVERIFIED), ("demo:1", DIGEST_A, "CC0-1.0")],
            expected_records=2,
            expected_root=d_root,
            expected_license_root=l_root,
        )

    # render_index_lines misuse
    with pytest.raises(InternalError):
        render_index_lines([untyped(("only", "two"))])
    with pytest.raises(InternalError, match="lock rules"):
        render_index_lines([("demo:1", "not-a-digest", "CC0-1.0")])
    with pytest.raises(InternalError, match="strictly ascending"):
        render_index_lines([entries[1], entries[0]])

    # parse_index_lines errors
    with pytest.raises(InternalError):
        parse_index_lines(untyped("str"))
    with pytest.raises(IntegrityError, match="linefeed"):
        parse_index_lines(raw[:-1])
    with pytest.raises(IntegrityError, match="valid JSON"):
        parse_index_lines(b"{bad\n")
    with pytest.raises(IntegrityError, match="canonical JSON"):
        parse_index_lines(f'["demo:1", "{DIGEST_A}", "CC0-1.0"]\n'.encode())
    with pytest.raises(IntegrityError, match="3-element array"):
        parse_index_lines(b'{"a":1}\n')
    with pytest.raises(IntegrityError, match="is invalid"):
        parse_index_lines(b'["demo:1","bad-digest","CC0-1.0"]\n')
    with pytest.raises(IntegrityError, match="strictly ascending"):
        parse_index_lines(
            canonical_json(["demo:2", DIGEST_B, "CC0-1.0"])
            + b"\n"
            + canonical_json(["demo:1", DIGEST_A, "CC0-1.0"])
            + b"\n"
        )


def test_verify_partial_rows_catches_every_tampering_vector() -> None:
    """Fabricated, altered, duplicate, and uncounted dropped rows all fail."""
    index = [
        ("demo:1", DIGEST_A, "CC0-1.0"),
        ("demo:2", DIGEST_B, "CC-BY-NC-4.0"),
        ("demo:3", DIGEST_C, UNVERIFIED),
    ]
    omissions = [
        OmissionEntry(license="CC-BY-NC-4.0", count=1, reason="non_commercial"),
        OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
    ]
    # Exact valid partial subset
    verify_partial_rows(index, [index[0]], omissions)

    # Exact valid by_reference (empty bundled rows)
    verify_partial_rows(
        index,
        [],
        [
            OmissionEntry(license="CC0-1.0", count=1, reason="unverified"),
            *omissions,
        ],
    )

    # Duplicate ID in index
    with pytest.raises(IntegrityError, match="duplicate _id"):
        verify_partial_rows([index[0], index[0]], [index[0]], [])

    # Duplicate bundled row
    with pytest.raises(IntegrityError, match="repeats _id"):
        verify_partial_rows(index, [index[0], index[0]], omissions)

    # Fabricated row not in index
    with pytest.raises(IntegrityError, match="fabricated"):
        verify_partial_rows(
            index, [index[0], ("demo:999", DIGEST_A, "CC0-1.0")], omissions
        )

    # Altered record hash
    with pytest.raises(IntegrityError, match="does not match the verified index"):
        verify_partial_rows(index, [("demo:1", DIGEST_C, "CC0-1.0")], omissions)

    # Altered license
    with pytest.raises(IntegrityError, match="does not match the verified index"):
        verify_partial_rows(index, [("demo:1", DIGEST_A, "MIT")], omissions)

    # Duplicate omission license entry
    with pytest.raises(IntegrityError, match="duplicate omission"):
        verify_partial_rows(
            index,
            [index[0]],
            [
                OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
                OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
            ],
        )

    # Dropped row without accounting for it in omissions
    with pytest.raises(IntegrityError, match="do not reconcile"):
        verify_partial_rows(index, [], omissions)


def test_render_attribution_and_license_notice() -> None:
    """`render_attribution` and `render_license_notice` emit deterministic docs."""
    reg = _registry()
    lock = _sample_lock(derived=False, empty=False)
    rs = lock.content.record_sets[0]
    lic = lock.licensing.record_sets[0]
    rs_digest = record_set_digest(
        rs.root_sha256, rs.schema_sha256, lic.license_root_sha256
    )
    manifest = BundleManifest(
        bundle_version=1,
        snapshot_id=lock.snapshot_id,
        licensing_id=lock.licensing_id,
        record_sets=(
            BundledRecordSet(
                name=rs.name,
                mode="rows_only",
                complete=False,
                total_rows=2,
                bundled_rows=1,
                record_set_digest=rs_digest,
                root_sha256=rs.root_sha256,
                license_root_sha256=lic.license_root_sha256,
                omissions=(
                    OmissionEntry(license=UNVERIFIED, count=1, reason="unverified"),
                ),
            ),
        ),
    )
    text = render_attribution(lock, manifest, reg)
    assert LEGAL_DISCLAIMER in text
    assert lock.snapshot_id in text
    assert "`fixture`" in text
    assert "partial (rows_only)" in text
    assert f"Omitted 1 row(s) under `{UNVERIFIED}` (unverified)" in text
    assert "`CC0-1.0`: redistribution=allowed" in text
    assert f"`{UNVERIFIED}`: unverified" in text

    # Derived empty lock (parents branch, zero licenses branch, complete branch)
    derived_lock = _sample_lock(derived=True, empty=True)
    drs = derived_lock.content.record_sets[0]
    dlic = derived_lock.licensing.record_sets[0]
    d_manifest = BundleManifest(
        bundle_version=1,
        snapshot_id=derived_lock.snapshot_id,
        licensing_id=derived_lock.licensing_id,
        record_sets=(
            BundledRecordSet(
                name=drs.name,
                mode="complete",
                complete=True,
                total_rows=0,
                bundled_rows=0,
                record_set_digest=record_set_digest(
                    drs.root_sha256, drs.schema_sha256, dlic.license_root_sha256
                ),
                root_sha256=drs.root_sha256,
                license_root_sha256=dlic.license_root_sha256,
            ),
        ),
    )
    derived_text = render_attribution(derived_lock, d_manifest, reg)
    assert f"Derived from parent `{DIGEST_C}`" in derived_text
    assert "complete, 0 of 0 rows" in derived_text
    assert "None (zero records in snapshot)" in derived_text

    # Misuse checks for render_attribution
    with pytest.raises(InternalError):
        render_attribution(untyped({}), manifest, reg)
    with pytest.raises(InternalError):
        render_attribution(lock, untyped({}), reg)
    with pytest.raises(InternalError):
        render_attribution(lock, manifest, untyped({}))

    # render_license_notice: verified with URL, verified without URL, unverified
    cc0_notice = render_license_notice("CC0-1.0", reg)
    assert "https://example.org/cc0" in cc0_notice
    assert LEGAL_DISCLAIMER in cc0_notice

    nc_notice = render_license_notice("CC-BY-NC-4.0", reg)
    assert "Commercial use: forbidden" in nc_notice
    assert "Cited provider statements" not in nc_notice

    unv_notice = render_license_notice(UNVERIFIED, reg)
    assert "Status: unverified" in unv_notice

    with pytest.raises(InternalError):
        render_license_notice("CC0-1.0", untyped({}))
    with pytest.raises(InternalError):
        render_license_notice("bad license!", reg)
