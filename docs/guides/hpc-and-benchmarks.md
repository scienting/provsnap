# HPC and Benchmark Workflows

This guide covers multi-source benchmark curation and offline compute-node workflows on shared high-performance computing clusters.

## Combine Multiple Sources in One Recipe

A single recipe can pin structures from RCSB PDB, compound annotations from PubChem, assay measurements from ChEMBL, and reference splits from Hugging Face Hub.
Provsnap pins each source independently and writes one combined lockfile whose snapshot identifier covers every source, file, schema, and record hash.

```toml
name = "cross-modality-cadd-benchmark"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-06-01

[source.select]
ids = ["pdb_00001tup", "pdb_00004hhb"]
record_sets = ["entries", "ligands"]

[[source]]
id = "pubchem"

[source.select.compounds]
ids = ["2244"]
```

Commit the recipe and the generated `.lock` file to your experiment repository.
Keep raw blobs and Parquet tables in the local store instead of Git.

## Stage on a Login Node and Run Offline on Compute Nodes

Compute nodes on many research clusters have no outbound internet access, and shared parallel filesystems often disallow or slow down concurrent cross-node file locks.
Use a two-step bundle workflow to separate network fetching from GPU or CPU training jobs.

1. On a login or data-transfer node with network access, run `provsnap lock` and write a portable `.zip` bundle archive.

```bash
export PROVSNAP_CONTACT="you@institution.edu"
export PROVSNAP_HOME="/scratch/$USER/provsnap-store"
# Set PROVSNAP_STORE_SHARED=1 whenever a group shares one store directory:
export PROVSNAP_STORE_SHARED=1

provsnap lock benchmark.toml --output benchmark.lock
provsnap bundle benchmark.lock benchmark.zip
```

2. Transfer `benchmark.lock` and `benchmark.zip` to node-local scratch storage (such as `$SLURM_TMPDIR`) or a shared project directory, then admit the snapshot into the target store with `provsnap sync`.

```bash
export PROVSNAP_HOME="$SLURM_TMPDIR/provsnap-store"
provsnap sync benchmark.lock --from benchmark.zip
```

`provsnap sync` verifies the lockfile, every blob hash, and every Parquet table digest inside a staging directory before admitting the snapshot into the store catalog.
If verification fails, the target store remains untouched.
If the bundle was created with license-gated omissions, pass `--allow-partial` to accept a verified partial snapshot instead of exiting with code 5.
Because partial bundles omit tables whose rows were filtered out, run `provsnap derive benchmark.lock --transform license_filter --mode commercial --output benchmark-redist.lock` before `provsnap bundle` whenever offline compute nodes need `provsnap.read_table` on the redistributable subset.

## Use Read-Only Stores Inside Containers

When mounting a pre-populated store read-only inside an `Apptainer` or `Singularity` container, point `PROVSNAP_HOME` at the mounted store and point `PROVSNAP_HOST_LOCKS` at a writable local directory if any network calls are needed.

```bash
export PROVSNAP_HOME="/mnt/readonly/provsnap-store"
export PROVSNAP_HOST_LOCKS="$TMPDIR/provsnap-host-locks"
```

Read-only verification and table loading do not write to the store:

```python
import provsnap

report = provsnap.verify("benchmark.lock", expect_id="sha256:...")
if not report.ok:
    raise RuntimeError("snapshot verification failed")

compounds = provsnap.read_table("benchmark.lock", "pubchem.compounds")
```

Passing `expect_id` pins your training or evaluation script to one exact snapshot digest so accidental lockfile edits fail fast before a long job starts.

## Create Temporal Splits and Publish Croissant Metadata

Use `provsnap derive` to split one verified parent lockfile into non-overlapping temporal training and test snapshots, each with its own cryptographic provenance back to the parent.

```bash
provsnap derive benchmark.lock --transform date_window --before 2024-01-01 --output train.lock
provsnap derive benchmark.lock --transform date_window --since 2024-01-01 --output test.lock
provsnap diff train.lock test.lock --records
```

When publishing a benchmark release to Zenodo or Hugging Face Hub, run `provsnap export` to emit license-gated Parquet tables, `ATTRIBUTION.md`, `snapshot.lock`, `croissant.json` (`prov:wasDerivedFrom` links are recorded automatically for derived locks), and optional manuscript files (`references.bib` and `data_availability.md` with `--paper-kit`).

```bash
provsnap export test.lock ./zenodo-release --format parquet --croissant --paper-kit
```

## Maintain a Shared Store

Set `PROVSNAP_STORE_SHARED=1` when sharing one store directory across a research group.
Over time, older experiments leave orphaned blobs and Parquet files behind.
Run garbage collection to reclaim space from files that no cataloged snapshot references.

```bash
provsnap gc --grace-days 7
```

If the SQLite catalog is lost or damaged while the snapshot files remain intact on disk, rebuild the catalog from the stored snapshots.

```bash
provsnap store rebuild
```
