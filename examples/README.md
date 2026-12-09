# Starter Recipes and Walkthroughs

This directory holds runnable starter recipes for every built-in provsnap adapter plus a zero-network Python walkthrough.
Every `.toml` recipe here is parsed and normalized automatically in `tests/unit/test_docs_site.py`, and the offline walkthrough runs end to end in the test suite.

| File | Adapter(s) | What It Demonstrates |
| --- | --- | --- |
| `fixture-offline.toml` | `fixture` | Zero-network 60-second demo: lock, verify, inspect licenses, derive, bundle, and export. |
| `offline-pubchem/` | `pubchem` | Zero-network real public-domain PubChem bundle (`raw.lock` and `raw.bundle.zip`) for compounds, label-filtered annotations, and NIH/NCATS BioAssays. |
| `walkthrough_offline.py` | `fixture` | Complete Python API walkthrough (`lock` -> `verify` -> `licenses` -> `read_table` -> `derive` -> `diff` -> `bundle` -> `sync` -> `export`). |
| `pdb-kinase.toml` | `rcsb` | Pin RCSB PDB entries, polymer entities, and `mmcif` coordinate files as of a fixed calendar date, then materialize `.cif.gz` files for `PyMOL`. |
| `pubchem-solubility.toml` | `pubchem` | Pin PubChem compounds plus HSDB `LogP` and `Solubility` annotations, then parse units and merge duplicates with `provsnap derive`. |
| `pubchem-admet.toml` | `pubchem` | Pin PubChem 24-descriptor compounds plus license-label-filtered (`CC0-1.0`, US public domain, `CC-BY-4.0`) ADMET, physicochemical, and toxicity annotations. |
| `pubchem-sbdd-tox.toml` | `pubchem` | Pin PubChem clinical phase, black-box warning, DrugCentral, ATC code, and LTKB liver-injury annotations for an SBDD compound panel. |
| `pubchem-binding-affinity.toml` | `pubchem` | Pin versioned BindingDB and ChEMBL `Ki`/`Kd` BioAssays (`bioactivities` plus target links) alongside compounds and PDBe 3D structure codes. |
| `chembl-egfr.toml` | `chembl` | Pin a numbered ChEMBL SQLite release and run a declarative `SELECT` query inside the read-only SQLite sandbox. |
| `hf-dataset.toml` | `huggingface` | Pin a Hugging Face Hub dataset to an exact 40-character Git commit SHA and materialize verified repository files. |
| `multi-source-cadd.toml` | `rcsb`, `pubchem` | Combine 3D protein structures and compound property annotations into a single cross-modality lockfile. |

## 1. Try Provsnap Offline in 60 Seconds

Run all commands below from inside `examples/` (`cd examples`).
`examples/.gitignore` ignores generated `*.lock`, `*.html`, `*-audit.md`, `*-export/`, `*-parquet/`, and `*-release/` outputs so `git status` stays clean.

No account, API key, or internet access is required for the built-in `fixture` adapter.

### Command Line

```bash
cd examples
provsnap lock fixture-offline.toml --output fixture.lock
provsnap verify fixture.lock
provsnap licenses fixture.lock
provsnap derive fixture.lock --transform license_filter --mode commercial --output commercial.lock
provsnap export commercial.lock ./fixture-export --paper-kit --include-files
```

### Python End-to-End Walkthrough

```bash
cd examples
python walkthrough_offline.py
```

This runs the entire lifecycle in a temporary directory and prints the resulting `snapshot_id`, license verdict, derived snapshot IDs, bundle sync confirmation, and exported file paths.

### Offline Public-Domain PubChem Bundle (Real Data, Zero Network)

Sync the committed strictly public-domain PubChem bundle (`CC0-1.0` and `LicenseRef-us-government-public-domain`), derive analysis-ready annotation and binding-affinity Parquet tables, and open an offline HTML pipeline explorer without making any API requests:

```bash
cd examples
provsnap sync offline-pubchem/raw.lock \
  --from offline-pubchem/raw.bundle.zip
provsnap derive offline-pubchem/raw.lock \
  --transform pubchem_compound_annotations \
  --output pubchem-annotations.lock
provsnap derive offline-pubchem/raw.lock \
  --transform pubchem_bioaffinity_table \
  --output pubchem-bioaffinity.lock
provsnap inspect pubchem-annotations.lock \
  --all --report-html annotations-explorer.html
provsnap inspect pubchem-bioaffinity.lock \
  --all --report-html bioaffinity-explorer.html
provsnap export pubchem-bioaffinity.lock ./bioaffinity-parquet --paper-kit
```

See [`offline-pubchem/README.md`](offline-pubchem/README.md) for details on the included compounds, label-filtered headings, and NIH/NCATS assays.

## 2. RCSB PDB Structures for PyMOL

Set your contact address once per shell session before calling public biomedical APIs:

```bash
cd examples
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock pdb-kinase.toml --output pdb-kinase.lock
provsnap export pdb-kinase.lock ./pdb-export --paper-kit --include-files
```

Passing `--include-files` verifies each stored blob's SHA-256 digest and writes `./pdb-export/files/pdb_00001tup.cif.gz` and `./pdb-export/files/pdb_00004hhb.cif.gz`, which open directly in `PyMOL` or `ChimeraX`.

## 3. PubChem Drug-Design Annotations and Unit Parsing

Lock compound descriptors plus HSDB `LogP` and `Solubility` annotations, then derive parsed numeric columns or deduplicated compound-level rows:

```bash
cd examples
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock pubchem-solubility.toml --output pubchem.lock
provsnap licenses pubchem.lock
provsnap derive pubchem.lock --transform pubchem_parse_annotations --output pubchem-parsed.lock
provsnap derive pubchem.lock --transform pubchem_merge_compounds --output pubchem-merged.lock
```

## 4. ChEMBL Sandboxed SQLite Queries

Pin a numbered ChEMBL SQLite release, verify its upstream checksum, and run a read-only `SELECT` query with depositor filtering:

```bash
cd examples
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock chembl-egfr.toml --output chembl-egfr.lock
provsnap verify chembl-egfr.lock
```

## 5. Hugging Face Hub Exact-Commit Pinning

Pin a Hugging Face Hub dataset to an exact 40-character commit SHA and materialize the verified dataset files:

```bash
cd examples
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock hf-dataset.toml --output hf-iris.lock
provsnap export hf-iris.lock ./hf-export --include-files
```

Verified files are written under `./hf-export/files/huggingface/dataset/scikit-learn/iris/`.

## 6. Multi-Source Cross-Modality Benchmark

Combine RCSB PDB structures and PubChem compound properties under one lockfile, split by public release date, and export a publication bundle with Croissant 1.1 metadata and manuscript citations:

```bash
cd examples
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock multi-source-cadd.toml --output cadd.lock
provsnap derive cadd.lock --transform date_window --before 2024-01-01 --output cadd-train.lock
provsnap derive cadd.lock --transform date_window --since 2024-01-01 --output cadd-test.lock
provsnap export cadd-test.lock ./cadd-release --format parquet --croissant --paper-kit --include-files
```

## Using Provsnap with an AI Coding Agent

Copy or point your coding agent at [`skills/provsnap/SKILL.md`](../skills/provsnap/SKILL.md) for a concise command cheat sheet, recipe templates, exit-code reference, and common workflow guardrails.
