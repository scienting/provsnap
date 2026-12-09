# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Offline end-to-end walkthrough of provsnap's core Python workflow.

Runs completely offline using the built-in `fixture` adapter inside an isolated
temporary workspace:

1. `lock` `examples/fixture-offline.toml` into `snapshot.lock`.
2. `verify` the lockfile and every stored Parquet table offline.
3. `licenses` to inspect the SPDX verdict without opening the store.
4. `read_table` to load a verified PyArrow table.
5. `derive` both a commercial license-filtered child lock and a temporal split.
6. `diff` the parent and derived locks at the per-record level.
7. `bundle` the commercial child lock into a `.zip` and `sync` it into a second,
   empty store offline.
8. `export` verified Parquet tables, Croissant 1.1 metadata, manuscript
   citations (`references.bib` and `data_availability.md`), and materialized
   raw artifacts under `files/`.
"""

import os
import tempfile
from pathlib import Path

import provsnap

EXAMPLES_DIR = Path(__file__).resolve().parent
OFFLINE_RECIPE = EXAMPLES_DIR / "fixture-offline.toml"


def run_walkthrough(workspace: Path) -> dict[str, object]:
    """Execute the full offline provsnap lifecycle inside `workspace`.

    Args:
        workspace: Empty directory used for temporary stores, locks, and exports.

    Returns:
        Summary dictionary of snapshot IDs, row counts, and exported paths.
    """
    store_a = workspace / "store-a"
    store_b = workspace / "store-b"
    host_locks = workspace / "host-locks"
    old_home = os.environ.get("PROVSNAP_HOME")
    old_locks = os.environ.get("PROVSNAP_HOST_LOCKS")

    try:
        os.environ["PROVSNAP_HOME"] = str(store_a)
        os.environ["PROVSNAP_HOST_LOCKS"] = str(host_locks)

        # 1. Lock the offline fixture recipe.
        lock_path = workspace / "snapshot.lock"
        locked = provsnap.lock(OFFLINE_RECIPE, output=lock_path)

        # 2. Verify every stored table against the lockfile's SHA-256 roots.
        verified = provsnap.verify(lock_path, expect_id=locked.snapshot_id)
        if not verified.ok:
            msg = "expected offline verification to succeed"
            raise RuntimeError(msg)

        # 3. Inspect licenses offline (reads only the lockfile).
        lic = provsnap.licenses(lock_path)

        # 4. Read a verified PyArrow table (`pl.from_arrow(table)` works directly).
        items = provsnap.read_table(lock_path, "fixture.items")

        # 5. Derive a commercial-only child lock and a temporal window lock.
        commercial_lock = workspace / "commercial.lock"
        commercial = provsnap.derive(
            lock_path,
            transform="license_filter",
            output=commercial_lock,
            params={"mode": "commercial"},
        )
        window_lock = workspace / "window.lock"
        windowed = provsnap.derive(
            lock_path,
            transform="date_window",
            output=window_lock,
            params={"since": "2020-01-01", "before": "2030-01-01"},
        )

        # 6. Diff the parent lock against the commercial child at record level.
        diff_report = provsnap.diff(lock_path, commercial_lock, records=True)

        # 7. Bundle the commercial lock and admit it into a clean offline store.
        bundle_path = workspace / "commercial.zip"
        provsnap.bundle(commercial_lock, bundle_path, require_complete=True)

        os.environ["PROVSNAP_HOME"] = str(store_b)
        synced = provsnap.sync(
            commercial_lock,
            from_bundle=bundle_path,
            expect_id=commercial.snapshot_id,
        )

        # 8. Export Parquet + Croissant 1.1 + paper kit + materialized files.
        export_dir = workspace / "release-export"
        exported = provsnap.export(
            commercial_lock,
            export_dir,
            fmt="parquet",
            croissant=True,
            paper_kit=True,
            include_files=True,
        )

        return {
            "snapshot_id": locked.snapshot_id,
            "verdict": lic.verdict,
            "items_rows": items.num_rows,
            "commercial_snapshot_id": commercial.snapshot_id,
            "window_snapshot_id": windowed.snapshot_id,
            "diff_change": str(diff_report.change),
            "synced_source": synced.source,
            "croissant_path": exported.croissant_path,
            "references_path": exported.references_path,
            "data_availability_path": exported.data_availability_path,
            "materialized_files": exported.materialized_files,
        }
    finally:
        if old_home is None:
            os.environ.pop("PROVSNAP_HOME", None)
        else:
            os.environ["PROVSNAP_HOME"] = old_home
        if old_locks is None:
            os.environ.pop("PROVSNAP_HOST_LOCKS", None)
        else:
            os.environ["PROVSNAP_HOST_LOCKS"] = old_locks


def main() -> None:
    """Run the offline walkthrough in a temporary directory and print results."""
    with tempfile.TemporaryDirectory(prefix="provsnap-walkthrough-") as tmp:
        summary = run_walkthrough(Path(tmp))
        for key, value in summary.items():
            print(f"{key}: {value}")  # noqa: T201 - interactive example output


if __name__ == "__main__":
    main()
