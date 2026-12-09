# ADR 0097: The Hugging Face Hub Adapter

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add the built-in `huggingface` adapter in `src/provsnap/sources/huggingface/` for pinning public Hugging Face Hub dataset and model repositories by exact commit SHA or `as_of` date without changing `lock-v1`.
We reserve `"huggingface"` in `RESERVED_IDS`, register `HuggingfaceAdapter` in `BUILT_IN_ADAPTERS`, and add the `HUGGINGFACE_HUB` limit group to `_net/policy.py`.
We verify downloaded Git LFS files against their tree-reported SHA-256 digests during normalization and assign per-record SPDX licenses through `license_key` rules in `licenses/registry.toml`.

## Context and Problem Statement

Public biomedical and machine learning benchmarks frequently distribute training datasets and model checkpoints on the Hugging Face Hub.
Locking a Hub repository in a reproducible way requires pinning an immutable Git commit SHA, recording the repository metadata and full file inventory at that revision, and hashing every downloaded file.
Because `lock-v1` already supports sources normalized by a declared `SelectionRule` through `OtherSource` ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md), [ADR 0084](0084-adapter-protocol-and-contract-suite.md)), a built-in `huggingface` adapter requires zero changes to the lockfile schema or known-answer vectors.

## Decision Outcome

We implement `HuggingfaceAdapter` under `src/provsnap/sources/huggingface/`, add `"huggingface"` to `RESERVED_IDS` while keeping `LOCK_SPECIFIED_SOURCES` unchanged, and register `"huggingface"` in `BUILT_IN_ADAPTERS`.

### Politeness and Ceilings

We add the `HUGGINGFACE_HUB` policy group (`name = "huggingface-hub"`, 5 requests per second, 4 connections) to `_net/policy.py`.
Its origins are `huggingface.co`, `cdn-lfs.hf.co`, `cdn-lfs-us-1.hf.co`, `cdn-lfs-eu-1.hf.co`, `cas-bridge.xethub.hf.co`, `transfer.xethub.hf.co`, `us.aws.cdn.hf.co`, and `eu.aws.cdn.hf.co`, each configured as a file host that resumes with a strong ETag.
Including the regional CDN and storage bridge origins allows file download redirects from `huggingface.co` without failing origin allowlist checks ([ADR 0032](0032-httpx2-behind-one-transport-module.md)).
Default ceilings are 500 requests per host and 4 GiB of downloaded bytes per plan ([ADR 0062](0062-request-and-byte-ceilings.md)).

### Selection, Pin Resolution, and Commit Selection

`HuggingfaceAdapter` declares a `SelectionRule` accepting `ids`, `ids_file`, and `record_sets`, defaulting to `{"repositories", "files"}`.
Each repository ID follows `<kind>:<owner>/<repo>`, where `<kind>` is `dataset` or `model`.

Pin resolution adapts cleanly to single-repository and multi-repository recipes:

1. **Rolling pins:** when a recipe states neither `release` nor `as_of`, `resolve` returns `releases = None` (with the newest commit SHA as `upstream_state` for a single repository) so `resolve_pin` produces a rolling pin and `plan` fetches each repository's HEAD commit on `main`.
2. **Exact commit SHA pins:** for a single repository with `release` set, `resolve` lists commits from `/api/<kind>s/<owner>/<repo>/commits/main`.
   If the stated 40-character hexadecimal SHA is older than the first page of commits, `resolve` probes `/api/<kind>s/<owner>/<repo>/revision/<sha>` and includes it when present.
3. **Date pins (`as_of`):** for a single repository, `resolve` keeps only the newest commit on each distinct UTC calendar date so `resolve_pin` selects the latest commit on or before `as_of` rather than breaking same-day ties by hexadecimal SHA order.
   For multiple repositories, `resolve` returns distinct commit calendar dates across all repositories as releases, and `plan` pins each repository independently to its newest commit on or before `pin.as_of` (marking repositories created later as `after_pin`).

Missing repositories returning HTTP 404 during planning are recorded in `Plan.missing` with reason `not_found`.

### Record Sets and LFS Verification

The adapter declares two `exact`-tier, `observed`-input record sets, both selected by `repo_id`:

- `huggingface.repositories` (`id_prefix = "hf.repo"`): one record per repository with `_id` as `hf.repo:<kind>:<owner>/<repo>`, `_public_on` from `createdAt` (`accession = True`), `repo_id`, `repo_type`, `revision`, `last_modified`, `card_license`, nullable `license_key`, `gated`, and `file_count`.
- `huggingface.files` (`id_prefix = "hf.file"`): one record per file in `/api/<kind>s/<owner>/<repo>/tree/<sha>?recursive=true` (skipping directories, sorted by `path`), with `_id` as `hf.file:<kind>:<owner>/<repo>:<percent_encoded_path>`, `_public_on` from the pinned commit date (`accession = False`), `repo_id`, `repo_ref` referencing `huggingface.repositories`, `revision`, `path`, `license_key`, hashed `content_sha256`, and unhashed `raw_sha256` and `raw_size`.

During `normalize`, every file whose tree entry carries an `lfs.oid` SHA-256 digest is checked against the downloaded blob's `raw_sha256`.
Any mismatch raises `IntegrityError` before records are yielded.

### Shipped License Tagging

Repository card license tags are normalized conservatively.
When a repository declares exactly one license matching a curated SPDX identifier (`Apache-2.0`, `BSD-3-Clause`, `CC-BY-4.0`, `CC-BY-NC-4.0`, `CC-BY-NC-ND-4.0`, `CC-BY-SA-4.0`, `CC0-1.0`, or `MIT`), `license_key` holds that canonical SPDX identifier; repositories with no license, multiple licenses, or an unrecognized tag receive `license_key = None`.
We declare `huggingface.repositories` and `huggingface.files` in `src/provsnap/licenses/registry.toml` with `columns = ["license_key"]` and matching rules citing canonical SPDX license URLs, so unmatched or null keys fall safely to `LicenseRef-provsnap-unverified` ([ADR 0030](0030-license-engine.md)).

## Related Decisions

- [ADR 0030](0030-license-engine.md): license registry format and conservative verdict rules.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): adapter protocol, `SelectionRule`, and reserved IDs.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): origin allowlist rules and redirect enforcement.
- [ADR 0062](0062-request-and-byte-ceilings.md): request and byte ceilings for planned runs.
- [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md): strict response validation for built-in adapters.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): adapter declarations and contract suite.
- [ADR 0095](0095-pubchem-api-adapter.md): per-record keyed license tagging in the engine.
