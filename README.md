![provsnap: Hash-pinned, license-audited lockfiles for biomedical and scientific datasets](docs/assets/banner.svg)

[![Python 3.12–3.15](https://img.shields.io/badge/python-3.12%E2%80%933.15-256B3C?style=flat-square&logo=python&logoColor=F6F9F2)](pyproject.toml) [![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-256B3C?style=flat-square)](LICENSE) [![Spec: lock-v1 Final](https://img.shields.io/badge/spec-lock--v1%20final-1C2821?style=flat-square)](docs/spec/lock-v1.md) [![Vectors: 920 + Blind Verifier](https://img.shields.io/badge/vectors-920%20%2B%20blind%20oracle-1C2821?style=flat-square)](docs/spec/README.md) [![Croissant 1.1 Validated](https://img.shields.io/badge/Croissant-1.1%20validated-2D4235?style=flat-square)](tests/croissant/test_mlcroissant_validation.py) [![REUSE Compliant](https://img.shields.io/badge/REUSE-3.3%20compliant-2D4235?style=flat-square)](REUSE.toml)

# Provsnap

**Hash-pinned, license-audited lockfiles for biomedical and scientific datasets.**

Provsnap is a free, Apache-2.0 Python library and command-line tool for datasets that others can rebuild, verify, and cite without a central server.
Write a short TOML recipe naming your sources and pins, and provsnap writes a cryptographic `snapshot.lock` recording the SHA-256 hash, upstream release, and audited SPDX license of every file and record.

![Provsnap end-to-end workflow](docs/assets/workflow-diagram.svg)

## Why Provsnap

- **Catch silent dataset drift:** PDB structures get revised, PubChem annotations change, and Hugging Face repositories move.
  Provsnap computes canonical RFC 8785 / RFC 6962 Merkle roots over every record so `provsnap verify` and `provsnap sync` tell you immediately whether your data matches the lock.
- **Audit licenses without guessing:** Depositor licenses vary row by row across public databases.
  Provsnap tags every record against an audited registry, refuses to guess unlisted licenses, and lets you derive commercial-only or temporal splits deterministically.
- **Zero-host, ready for papers and HPC:** Commit only the `.toml` recipe and `.lock` file to Git.
  Move verified `.zip` bundles to air-gapped compute nodes, load verified PyArrow tables straight into Polars, or export PyMOL `.cif.gz` files, Croissant 1.1 metadata, `references.bib`, and `data_availability.md` in one command.

## See It in Action

![Provsnap CLI demo locking, verifying, auditing licenses, and exporting PyMOL structures](docs/assets/terminal-demo.svg)

## Try It Offline in 60 Seconds

Install from a local checkout (requires Python 3.12+ on Linux or macOS):

```bash
pip install -e .
```

Or run inside the managed `pixi` environment with `pixi run provsnap ...`.
Try the built-in offline `fixture` adapter with zero accounts or network calls:

```bash
provsnap lock examples/fixture-offline.toml --output fixture.lock
provsnap verify fixture.lock
provsnap licenses fixture.lock
provsnap export fixture.lock ./fixture-export --paper-kit --include-files
```

Or run the complete end-to-end Python walkthrough in a temporary directory:

```bash
python examples/walkthrough_offline.py
```

Load any verified record set directly into PyArrow or Polars:

```python
import polars as pl
import provsnap

df = pl.from_arrow(provsnap.read_table("fixture.lock", "fixture.items"))
```

## Where to Go Next

| Resource | What You Will Find |
| --- | --- |
| [Quickstart](docs/quickstart.md) | Install, configure `PROVSNAP_CONTACT`, lock RCSB / PubChem / ChEMBL / Hugging Face, and run offline bundles and exports. |
| [Starter Recipes & Walkthrough](examples/README.md) | Six tested `.toml` recipes (including PyMOL structures and multi-source CADD) plus `walkthrough_offline.py`. |
| [Agent Skill (`SKILL.md`)](skills/provsnap/SKILL.md) | Drop-in skill file for coding agents with command cheat sheets, recipe templates, exit codes, and guardrails. |
| [HPC & Benchmark Workflows](docs/guides/hpc-and-benchmarks.md) | Login-node staging, shared lab stores (`PROVSNAP_STORE_SHARED=1`), read-only containers, and temporal splits. |
| [API Reference](docs/api.md) | Public synchronous (`provsnap`) and asynchronous (`provsnap.aio`) Python interfaces. |
| [Lock-File Specification (`lock-v1`)](docs/spec/README.md) | Approved normative hash specification, 920 known-answer vectors, and permanent golden v1 lockfile. |
| [Architecture Decisions](docs/adr/index.md) | Source-cited design records explaining every architectural and security choice. |

## Architecture

Provsnap isolates all hashing, canonicalization, Merkle roots, license evaluation, and schema checks inside a pure functional core (`src/provsnap/_core/`) with zero disk, network, clock, or randomness access, enforced by AST and import guards.

![Provsnap hexagonal architecture showing pure core behind six ports](docs/assets/architecture.svg)

## Status

Provsnap is ready for its 0.1 release.
The approved lockfile specification ([lock-v1](docs/spec/lock-v1.md), with 920 known-answer vectors and a permanent golden lockfile), the pure core, the polite network layer, the content-addressed store, and the Parquet table store are implemented.
Portable bundles, upstream-rebuilding sync, snapshot diffing, deterministic derivations, license inspection, publication-kit export, and `mlcroissant`-validated Croissant 1.1 export are also complete.
Built-in source adapters cover the RCSB Protein Data Bank (`rcsb`), PubChem (`pubchem`, API and bulk paths), EMBL-EBI ChEMBL (`chembl`), Hugging Face Hub (`huggingface`), and an offline `fixture` adapter.
The command-line interface (`lock`, `verify`, `licenses`, `bundle`, `sync`, `diff`, `derive`, `export`, `gc`, and `store rebuild`) and the Python API (`provsnap.lock`, `provsnap.verify`, `provsnap.licenses`, `provsnap.read_table`, `provsnap.bundle`, `provsnap.sync`, `provsnap.diff`, `provsnap.derive`, `provsnap.export`, and `provsnap.aio`) run end to end.
The adapter protocol (`provsnap.sources`) and contract suite (`provsnap.testing`) remain provisional until 0.2.
See the [Quickstart](docs/quickstart.md), [HPC and Benchmark Workflows](docs/guides/hpc-and-benchmarks.md), and [starter recipes](examples/README.md) to get started.

## Platforms

| Platform | Status |
| --- | --- |
| Linux | Supported and tested |
| macOS | Supported but untested: no tests run on macOS yet |
| Windows | Not supported |

Provsnap requires Python 3.12 or later.
The tests run on Python 3.12, 3.13, 3.14, and 3.15 on Linux.

## Development

[`CONTRIBUTING.md`](CONTRIBUTING.md) explains how to set up a development environment and run the checks.
Pull requests from outside contributors are not accepted yet.

## How We Build Provsnap

We may use AI coding assistants when we build provsnap, and we describe how here so that anyone who relies on it can judge how it was made.
These tools may help draft code, tests, specifications, and documentation, under our direction and subject to our review.
Provsnap itself contains no AI model, makes no calls to AI services, and sends none of your data to one.

### Tools and Models

We may use commercially available AI models and coding tools.
The specific tools and models can change as the field moves, so we do not list them here.

### What We Decide, and How We Review

- **We make the design decisions.**
  We record significant decisions in [architecture decision records](docs/adr/index.md).
  An AI tool may help write a decision down, but a new or changed decision takes effect only after our review.
- **Changes reach `main` in small, reviewed batches.**
  Work may collect on a development branch first, and it reaches `main` only through a pull request that we review and merge ourselves.
- **Work can be reviewed by more than its author.**
  Work that an AI tool drafts may also be reviewed by a separate agent that did not write it, before it comes to us for review.
- **Automated checks run before a change merges.**
  They may include formatting, linting, type checking, license checks, grammar checks, tests across supported Python versions, coverage floors, and mutation testing, which could show where tests miss faults.
- **Formats can be verified independently.**
  Where we define a file format, a normative specification with known-answer vectors, and a verifier written only from that specification, could check the implementation ([ADR 0016](docs/adr/0016-normative-specification-and-blind-verifier.md)).
- **Claims can be checked against their sources.**
  Documentation drafted with AI help may be reviewed against its sources, and we may keep a list of claims that no source could confirm, to verify ourselves.

We do not mark individual commits as AI-assisted, so this section applies to the whole repository.
We are responsible for every commit, whatever tools helped draft it.

## License

Provsnap is licensed under the [Apache License, Version 2.0](LICENSE).
See also [NOTICE](NOTICE).
Code, docs, and the spec text are Apache-2.0; data, such as test fixtures and the lock specification's known-answer vectors, is [CC0-1.0](LICENSES/CC0-1.0.txt) or public domain.

<!-- REUSE-IgnoreStart -->

Copyright 2026 Scienting.

<!-- REUSE-IgnoreEnd -->
