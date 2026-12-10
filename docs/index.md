![provsnap: Rebuild, verify, and cite the exact datasets behind your scientific results](assets/banner.svg)

# Provsnap

**Rebuild, verify, and cite the exact datasets behind your scientific results.**

Public scientific databases change without notice, and their licenses differ from record to record.
Provsnap pins the exact data behind your results, so you can prove later that nothing has changed and know which records you are allowed to use.
Collaborators, reviewers, and readers get one small file to rebuild, check, and cite the same dataset, with no server or account required.
A TOML recipe declares your sources and pins, and provsnap writes a cryptographic `snapshot.lock` recording the SHA-256 hash, upstream release or revision, and audited SPDX license of every file and record.

![Provsnap end-to-end workflow](assets/workflow-diagram.svg)

## Why Provsnap

- **Cryptographic verification:** Every record, schema, and file enters canonical SHA-256 / Merkle digests so `provsnap verify` and `provsnap sync` detect corruption or upstream drift immediately.
- **Audited license governance:** Every record carries an audited SPDX or `LicenseRef-` identifier from our shipped registry; unlisted depositors are never guessed.
- **Built for real scientific workflows:** Load verified PyArrow tables into Polars, split datasets deterministically by date or license, move `.zip` bundles to air-gapped HPC nodes, or export PyMOL `.cif.gz` structures, Hugging Face files, Croissant 1.1 metadata, and manuscript citations (`--paper-kit`).

## Try It Offline in 60 Seconds

```bash
provsnap lock examples/fixture-offline.toml --output fixture.lock
provsnap verify fixture.lock
provsnap licenses fixture.lock
provsnap export fixture.lock ./fixture-export --paper-kit --include-files
```

## Platforms

Provsnap requires Python 3.12 or later.
It supports Linux and macOS, and does not support Windows.

| Platform | Status |
| --- | --- |
| Linux | Supported and tested on Python 3.12, 3.13, 3.14, and 3.15 |
| macOS | Supported but untested: no tests run on macOS yet |
| Windows | Not supported |

## Contents

- [Quickstart](quickstart.md): install provsnap, run the 60-second offline demo, lock real sources, read verified tables, and move bundles offline.
- [HPC and Benchmark Workflows](guides/hpc-and-benchmarks.md): multi-source benchmarks, login-node staging, shared stores, and read-only container stores.
- [RCSB PDB Structures](guides/rcsb-structures.md): post-legacy extended PDB IDs, Search API v2 queries, CSM licensing, multi-kind files, and analysis-ready Parquet derivations.
- [API Reference](api.md): the public synchronous and asynchronous Python interfaces.
- [Lock-File Specification](spec/README.md): the normative, approved definition of lock version 1 and of every hash in it, with its known-answer vectors.
- [Architecture Decision Records](adr/index.md): our design decisions, each with its context, the prior art, the options we weighed, the rules we chose, and the questions that remain open.
- Starter recipes and an offline Python walkthrough live in `examples/` in the repository, and a drop-in coding-agent guide lives in `skills/provsnap/SKILL.md`.
