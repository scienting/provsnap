---
name: provsnap
description: Rebuild, verify, and cite the exact datasets behind your scientific results. Pin, verify, license-audit, derive, bundle, and export reproducible scientific and biomedical datasets using provsnap lockfiles (RCSB PDB, PubChem, ChEMBL, Hugging Face Hub, and offline fixtures).
---

# Using Provsnap

Provsnap lets you rebuild, verify, and cite the exact datasets behind your scientific results.
Public scientific databases change without notice, and their licenses differ from record to record.
Provsnap pins the exact data in a small lockfile (`snapshot.lock`), proves later that nothing has changed, and shows which records you are allowed to use, with no server or account required.
Use this skill whenever you need to pin upstream datasets, verify local Parquet tables, audit per-record SPDX licenses, or create reproducible temporal and commercial subsets.
It also covers moving datasets to offline HPC clusters and exporting PyMOL structures, Hugging Face files, Croissant 1.1 metadata, and manuscript citations.

## Core Mental Model

- **Recipes (`*.toml`)** declare which sources, pins, IDs, queries, and record sets you want.
- **Lockfiles (`*.lock`)** record exact SHA-256 digests (`snapshot_id` for content, `licensing_id` for license assessment), upstream releases, and record counts.
  Commit recipes and lockfiles to Git; keep raw blobs and Parquet tables in the local store (`$PROVSNAP_HOME`, default `~/.local/share/provsnap/store` on Linux and `~/Library/Application Support/provsnap/store` on macOS).
- **Verified reads:** `provsnap.read_table(lock, record_set)` verifies the stored Parquet table against the lockfile's SHA-256 roots before returning a PyArrow `Table`.
- **No guessed licenses:** Unlisted depositors default to `LicenseRef-provsnap-unverified` and produce a `blocked` verdict until audited or filtered out with `provsnap derive`.

## Quick Environment Setup

Set a contact email before calling public APIs (`rcsb`, `pubchem`, `chembl`, `huggingface`):

```bash
export PROVSNAP_CONTACT="you@institution.edu"
# Optional: custom store root (defaults to per-user data dir)
export PROVSNAP_HOME="$HOME/.local/share/provsnap/store"
# Set when sharing one store directory across a lab or HPC group
export PROVSNAP_STORE_SHARED=1
```

For offline demos and tests using the built-in `fixture` adapter, `PROVSNAP_CONTACT` is not needed.

## Command Cheat Sheet

| Goal | Command |
| --- | --- |
| Lock a recipe into `snapshot.lock` | `provsnap lock recipe.toml --output snapshot.lock` |
| Verify stored tables and blobs offline | `provsnap verify snapshot.lock --expect-id sha256:...` |
| Inspect license verdict offline (no store needed) | `provsnap licenses snapshot.lock` |
| Compare two lockfiles (add `--records` for per-ID diffs) | `provsnap diff a.lock b.lock --records` |
| Derive a commercial-only child lockfile | `provsnap derive snapshot.lock --transform license_filter --mode commercial --output commercial.lock` |
| Derive a temporal split (`since` inclusive, `before` exclusive) | `provsnap derive snapshot.lock --transform date_window --since 2020-01-01 --before 2025-01-01 --output train.lock` |
| Parse PubChem drug-design units / merge HSDB / flag ChEMBL overlap | `provsnap derive pubchem.lock --transform pubchem_parse_annotations --output parsed.lock` |
| Pack a portable offline `.zip` bundle | `provsnap bundle snapshot.lock snapshot.zip` |
| Admit a bundle into a store (offline) | `provsnap sync snapshot.lock --from snapshot.zip` |
| Verify local store or rebuild missing source sets from upstream | `provsnap sync snapshot.lock` |
| Export Parquet/CSV + Croissant 1.1 + BibTeX + Data Availability + raw files | `provsnap export snapshot.lock ./out --format parquet --croissant --paper-kit --include-files` |
| Reclaim unused blobs and old temp files | `provsnap gc --grace-days 7` |
| Rebuild SQLite catalog from files on disk | `provsnap store rebuild` |

Add `--json` to any command for stable machine-readable output.

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success (including `lock` with any license verdict). |
| `2` | Usage error, invalid recipe, or refused input file. |
| `3` | License gate blocked (`bundle --require-complete` omitted rows). |
| `4` | Integrity failure, corrupt local/bundle bytes, `exact`-tier mismatch, or `--expect-id` mismatch. |
| `5` | Upstream drift (`membership`, `dated`, or `forward` mismatch) or partial bundle without `--allow-partial`. |
| `6` | Upstream HTTP/network failure or malformed upstream response. |
| `7` | Store error or store locked (`gc` / `store rebuild` while another run holds the lock). |

## Recipe Patterns by Source

### Offline Fixture (`fixture`)

```toml
name = "fixture-demo"
version = "1"

[[source]]
id = "fixture"
release = "2026.1"

[source.select]
ids = ["a001", "a002"]
record_sets = ["items", "notes"]
```

### RCSB PDB (`rcsb`) with PyMOL-Ready `mmcif` Files

```toml
name = "pdb-kinase"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-01-15

[source.select]
ids = ["1TUP", "4HHB"]
record_sets = ["entries", "polymer_entities", "files"]
files = ["mmcif"]
```

Run `provsnap export pdb.lock ./out --include-files` to materialize verified `.cif.gz` files under `./out/files/` for `PyMOL` or `ChimeraX`.

### PubChem (`pubchem`)

```toml
name = "pubchem-solubility"
version = "1"

[[source]]
id = "pubchem"

[source.select.compounds]
ids = ["2244", "3672"]

[[source.select.compounds.headings]]
heading = "Solubility"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }
```

### EMBL-EBI ChEMBL (`chembl`)

```toml
name = "chembl-egfr"
version = "1"

[[source]]
id = "chembl"
release = "37"

[[source.select.query]]
name = "egfr_activities"
sql = "SELECT activity_id, src_id, year, pchembl_value FROM activities WHERE pchembl_value IS NOT NULL"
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
```

### Hugging Face Hub (`huggingface`)

```toml
name = "hf-iris"
version = "1"

[[source]]
id = "huggingface"
release = "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d"

[source.select]
ids = ["dataset:scikit-learn/iris"]
record_sets = ["repositories", "files"]
```

Run `provsnap export hf.lock ./out --include-files` to materialize verified repo files under `./out/files/huggingface/dataset/<owner>/<repo>/`.

## Python API Pattern

```python
import polars as pl
import provsnap

locked = provsnap.lock("recipe.toml", output="snapshot.lock")
report = provsnap.verify(locked, expect_id=locked.snapshot_id)
assert report.ok

# Inspect license verdict offline
lic = provsnap.licenses(locked)
print(lic.verdict, lic.commercial_use)

# Load verified Arrow table into Polars without string-buffer copies
table = provsnap.read_table(locked, "rcsb.entries")
df = pl.from_arrow(table)
```

For async code (`asyncio` or `trio`), await the matching functions in `provsnap.aio` (`provsnap.aio.lock`, `verify`, `licenses`, `read_table`, `bundle`, `sync`, `diff`, `derive`, `export`).

## Common Pitfalls to Avoid

1. **Offline `read_table` after partial bundles:** Partial bundles omit tables whose rows were filtered out by the license gate.
   Always run `provsnap derive parent.lock --transform license_filter --mode commercial --output subset.lock` *before* `provsnap bundle` when offline consumers need `provsnap.read_table`.
2. **Missing structure/repo files after export:** By default `provsnap export` writes Parquet/CSV tables only.
   Pass `--include-files` (or `include_files=True`) to materialize verified `rcsb.files` (`.cif.gz`/`.bcif.gz`), `huggingface.files`, and complete pinned artifacts under `files/`.
3. **Never edit `.lock` files by hand:** Any edit breaks `snapshot_id` or `licensing_id` and fails strict reading with exit code 2 or 4.
   Use `provsnap derive` to create filtered or windowed child locks.
4. **Never guess SPDX identifiers:** If a dataset shows `verdict: blocked` with `LicenseRef-provsnap-unverified`, inspect `provsnap licenses snapshot.lock`, verify the primary source terms, or filter to verified rows with `provsnap derive --transform license_filter`.
