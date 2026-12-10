# Quickstart

Provsnap lets you rebuild, verify, and cite the exact datasets behind your scientific results.
It turns a TOML recipe into a hash-pinned lockfile and verified local Parquet tables.
Every file and every record carries its SHA-256 digest, a pinned upstream release or revision, and an audited license identifier.

## Install

Provsnap requires Python 3.12 or later on Linux or macOS.
Install from a local clone in editable mode:

```bash
pip install -e .
```

If you use `pixi`, run `pixi install` and prefix commands with `pixi run`.

## Try It Offline in 60 Seconds

Before making any network requests, try the built-in offline `fixture` adapter from the repository root:

```bash
provsnap lock examples/fixture-offline.toml --output fixture.lock
provsnap verify fixture.lock
provsnap licenses fixture.lock
provsnap export fixture.lock ./fixture-export --paper-kit --include-files
```

You can also run `python examples/walkthrough_offline.py` to exercise locking, verification, license inspection, derivations, diffing, offline bundle sync, and export in a temporary directory.

![Provsnap CLI demo locking, verifying, auditing licenses, and exporting PyMOL structures](assets/terminal-demo.svg)

## Configure Contact and Store Paths

Public biomedical and scientific APIs require a contact address in the `User-Agent` header.
Set `PROVSNAP_CONTACT` in your shell before running online locks.

```bash
export PROVSNAP_CONTACT="you@institution.edu"
export PROVSNAP_HOME="$HOME/.local/share/provsnap"
```

When `PROVSNAP_HOME` is unset, provsnap uses the standard per-user data directory for your platform.

## Lock a Dataset from RCSB PDB

Create `pdb_kinase.toml` to pin a set of PDB entries and their polymer entities as of a fixed calendar date.

```toml
name = "pdb-kinase-pilot"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-01-15

[source.select]
ids = ["pdb_00001tup", "pdb_00004hhb"]
record_sets = ["entries", "polymer_entities"]
```

Run `provsnap lock` to fetch, verify, normalize, and write `pdb_kinase.lock`.

```bash
provsnap lock pdb_kinase.toml --output pdb_kinase.lock
```

Verify the lockfile and every stored Parquet table offline at any time.

```bash
provsnap verify pdb_kinase.lock
```

## Read Verified Tables in Python

Use `provsnap.read_table` to load a Parquet record set only after verifying its lockfile digest.

```python
import provsnap

result = provsnap.lock("pdb_kinase.toml", output="pdb_kinase.lock")
report = provsnap.verify("pdb_kinase.lock", expect_id=result.snapshot_id)
assert report.ok

entries = provsnap.read_table(result, "rcsb.entries")
print(entries.column_names)
```

Because `provsnap.read_table` returns a PyArrow `Table`, it converts into Polars or pandas without copying string buffers:

```python
import polars as pl
import provsnap

df = pl.from_arrow(provsnap.read_table("pdb_kinase.lock", "rcsb.entries"))
```

Every table includes `_id`, `_public_on`, `_public_precision`, and `_license` columns so downstream analysis stays traceable to the exact upstream record.

## Built-in Source Adapters

Provsnap ships four public data adapters plus an offline `fixture` adapter for local testing.

### PubChem API (`pubchem`)

Pin 24 cross-path-equal compound descriptors, PUG View annotations, and version-pinned BioAssays with per-depositor license tagging via `source_dsn` (see the [PubChem Annotations Guide](guides/pubchem-annotations.md) for ADMET, SBDD, and toxicology headings).

```toml
name = "pubchem-aspirin"
version = "1"

[[source]]
id = "pubchem"

[source.select.compounds]
ids = ["2244", "3672"]

[[source.select.compounds.headings]]
heading = "LogP"
```

### EMBL-EBI ChEMBL (`chembl`)

Pin a numbered ChEMBL SQLite release, verify its upstream `checksums.txt` SHA-256 digest, and run declarative `SELECT` queries inside our read-only SQLite sandbox.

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

Pin datasets or models to exact 40-character Git commit SHAs and record repository metadata and file hashes.

```toml
name = "hf-iris-reference"
version = "1"

[[source]]
id = "huggingface"
release = "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d"

[source.select]
ids = ["dataset:scikit-learn/iris"]
record_sets = ["repositories", "files"]
```

## Move Snapshots Offline with Bundles

Pack a locked snapshot into a self-verifying `.zip` bundle archive, transfer it to another machine, and admit it into a local store without network access.

```bash
provsnap bundle pdb_kinase.lock pdb_kinase.zip
provsnap sync pdb_kinase.lock --from pdb_kinase.zip
```

By default, `provsnap bundle` omits records whose license restricts commercial redistribution and writes `ATTRIBUTION.md` and `LICENSES/` notices inside the archive.
Pass `--allow-noncommercial` to include noncommercial records for academic use, or `--require-complete` to fail with exit code 3 if any record would be omitted.
When a collaborator needs to run `provsnap.read_table` offline over a redistributable subset, derive a filtered lockfile first (`provsnap derive ... --transform license_filter`) and bundle the derived lockfile so every table in the archive is complete and verifiable.
Without `--from`, `provsnap sync pdb_kinase.lock` verifies your local store and rebuilds missing source record sets from upstream.

## Compare, Derive, and Export Snapshots

Compare two lockfiles directly, or pass `--records` to verify stored tables and report added, removed, and modified record identifiers.

```bash
provsnap diff baseline.lock updated.lock --records
```

Derive a deterministic child snapshot filtered by license policy or temporal window without re-fetching upstream data.

```bash
provsnap derive pdb_kinase.lock --transform license_filter --mode commercial --output commercial.lock
provsnap derive pdb_kinase.lock --transform date_window --since 2020-01-01 --before 2025-01-01 --output train.lock
```

Export verified Parquet or CSV tables alongside `snapshot.lock`, `ATTRIBUTION.md`, MLCommons Croissant 1.1 metadata (`croissant.json`), optional publication files (`references.bib` and `data_availability.md` via `--paper-kit`), and optional materialized raw structure/artifact files under `files/` (`--include-files`).

```bash
provsnap export commercial.lock ./release-export --format parquet --croissant --paper-kit --include-files
```

## Inspect and Interpret License Verdicts

Inspect the license verdict and per-record-set license breakdown of any lockfile offline, with no local store or network access required:

```bash
provsnap licenses pdb_kinase.lock
```

Every lockfile records a dataset-level verdict computed from our shipped license registry (`src/provsnap/licenses/registry.toml`).

| Verdict | Meaning |
| --- | --- |
| `ok` | Every record carries a verified permissive or public-domain license with no extra obligations. |
| `ok-with-obligations` | Every record is verified, and at least one requires attribution, share-alike, or noncommercial terms. |
| `blocked` | One or more records have an unverified, conflicting, unknown-redistribution, or redistribution-forbidden license and cannot be redistributed as a complete set. |

Unlisted depositors and custom repository licenses never receive a guessed SPDX identifier.
They default to `LicenseRef-provsnap-unverified` until audited and added to the registry.

## Where to Go Next

- Browse starter recipes (including PyMOL structure exports, RCSB Search API v2 SBDD/protein ML workflows, and multi-source CADD benchmarks) in `examples/README.md`, or read the [RCSB PDB Structures Guide](guides/rcsb-structures.md).
- Point your coding agent at `skills/provsnap/SKILL.md` for a compact command and recipe reference.
- Read [HPC and Benchmark Workflows](guides/hpc-and-benchmarks.md) for air-gapped compute nodes, shared lab stores, and container workflows.
- See the [API Reference](api.md) for the full synchronous (`provsnap`) and asynchronous (`provsnap.aio`) interfaces, or [Lock-File Specification](spec/README.md) for exact hash definitions.
