# ADR 0017: The Lock in Three Parts: Content, Licensing, Context

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

Beside `lock_version`, a lock has three parts: `content`, the identity of the data, hashed into `snapshot_id`; `licensing`, the license assessment, hashed into its own `licensing_id`; and `context`, what differs between rebuilds, which no ID covers.
`content` is kept pure by five rules: only pinned artifacts, no run-dependent values, sorted arrays, normalized values, and per-request retrievals moved to the retrieval manifest.
The reason is citation: a paper cites a snapshot ID to say what data a model saw, and that ID must change when the data changes, not when a license rule is corrected or the same data is fetched again.
The one exception is a selection that itself filters by license label, whose `content` names the registry version it was resolved against.

## Context and Problem Statement

A paper cites a snapshot ID to say what data a model saw.
That ID should change when the data changes, and not when a legal opinion or a registry correction changes a license rule, or when the same data is fetched again.
The design plan gave the lock two halves: `content`, which the snapshot ID hashes, and `context`, which holds what differs between rebuilds.
Our review of the design on 2026-11-27 found that its example still let rebuild-dependent values into `content`:

- **License assessment:** The license map, the license counts, and the verdict sat in `content`, so a registry correction or a later legal opinion would give byte-identical data a new snapshot ID.
  The verdict's reasons were English prose, so rewording one would change the ID too.
- **Response bytes:** Two identical requests to RCSB Search, the search service of the Research Collaboratory for Structural Bioinformatics (RCSB), returned different bytes, because each response carries a fresh `query_id`.
  GraphQL and PUG-REST responses repeated byte for byte; their bytes still depend on which IDs share a batch.
- **The clock:** A rolling source recorded its retrieval time in `content`: during the review, the local date was 2026-11-27, while the providers' `Date` headers said 2026-11-28.
- **Order:** RFC 8785 sorts object keys and leaves arrays in place, and the lock's arrays had no stated order.
  RFC 8785 says that "array element order MUST NOT be changed" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
- **Size:** One retrieval entry per request would put about 101,000 entries into a lock of 100,000 PubChem compounds.

Most of these findings share one cause: the identifier covers values that change when the data does not, whether a license assessment, how the data was fetched, or an unstated order.
Several content-addressed systems, among them Git ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)) and SLSA provenance ([SLSA provenance](https://slsa.dev/spec/v1.1/provenance)), separate what is identified from what is recorded about it, as the next section shows.
The last finding, size, is a cost of putting per-request detail in the lock at all.

## Decision Drivers

- The snapshot ID changes exactly when the data changes.
- A license-only change is visible and kept separate from a data change.
- Two independent rebuilds of one recipe on one upstream state give one snapshot ID.
- The ID does not depend on the order of the recipe, the batching of requests, or the clock.
- The lock still accounts for the license of every row.
- The lock stays small enough to read, review, and commit.
- Evidence of what was fetched is kept, even when it is not part of the ID.

## Prior Art and Market

| System | What its identifier covers | What it keeps beside the identifier |
| --- | --- | --- |
| Git | A tree object lists "the SHA-1 hash of a blob or subtree with its associated mode, type, and filename" ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)) | A commit adds the author, the committer, timestamps, and a message, so the same tree committed twice gets "a different hash value because of different creation time and author data" ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)) |
| OCI (Open Container Initiative) images | A descriptor's digest "uniquely identifies content by taking a collision-resistant hash of the bytes" ([OCI descriptors](https://github.com/opencontainers/image-spec/blob/main/descriptor.md)); the manifest references the configuration "by digest" ([OCI manifest](https://github.com/opencontainers/image-spec/blob/main/manifest.md)) | Annotations on the manifest; the configuration, which the digest chain covers, may still hold a `created` date and time ([OCI configuration](https://github.com/opencontainers/image-spec/blob/main/config.md)) |
| in-toto attestations | A Statement's `subject` lists artifacts, each of which "MUST have `digest` set", and "Subject artifacts are matched purely by digest" ([in-toto Statement](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md)) | The predicate, which holds the claims about the subject |
| SLSA (Supply-chain Levels for Software Artifacts) provenance | `buildDefinition`, "The input to the build" ([SLSA provenance](https://slsa.dev/spec/v1.1/provenance)) | `runDetails`, "Details specific to this particular execution of the build", including metadata "about this particular execution" ([SLSA provenance](https://slsa.dev/spec/v1.1/provenance)) |
| Sigstore bundles | The content: a signature "over a message", typically an artifact hash ([Sigstore bundle](https://docs.sigstore.dev/about/bundle/)) | Verification material, "along with supporting metadata like transparency log entries and timestamps" ([Sigstore bundle](https://docs.sigstore.dev/about/bundle/)) |
| IPFS | A CID (content identifier), which "depends on both the content *and* how that content is structured", such as chunk size, codec, and CID version ([IPFS CIDs](https://docs.ipfs.tech/concepts/content-addressing/)) | Nothing: two identical files "can produce different CIDs" under different settings |
| npm lockfiles | Per package, an `integrity` string, "A `sha512` or `sha1` Standard Subresource Integrity string for the artifact" ([npm lockfile documentation](https://docs.npmjs.com/cli/configuring-npm/package-lock-json)) | Per package, `resolved`, "The place where the package was actually resolved from" ([npm lockfile documentation](https://docs.npmjs.com/cli/configuring-npm/package-lock-json)) |
| Provsnap lock | `snapshot_id` over `content`; `licensing_id` over `licensing` | `context`, covered by no ID |

The closest models are Git and SLSA.
Git separates the tree, which identifies the content, from the commit, which records who made it and when; provsnap separates `content` from `context` in the same way.
SLSA separates what defines a build from what describes one run of it; provsnap's `context` is the counterpart of `runDetails`.

Two systems in the table, OCI and IPFS, show what goes wrong without the split.
An OCI image's identity reaches its configuration, which may carry a creation time, so two builds of one image at different times can differ.
The Reproducible Builds project's `SOURCE_DATE_EPOCH` exists so that build tools can "produce reproducible output" despite such timestamps ([Reproducible Builds, SOURCE_DATE_EPOCH](https://reproducible-builds.org/docs/source-date-epoch/)).
The second is IPFS, which gives two identical files different identifiers when they were chunked differently ([IPFS CIDs](https://docs.ipfs.tech/concepts/content-addressing/)), and that is the same hazard as hashing response bytes that depend on how IDs were batched.

None of the systems in the table has a second identity for a legal assessment.
A license assessment is the part of a provsnap lock that changes for reasons outside the data: a registry correction, or a new legal opinion.
Researchers who cite a snapshot need its ID to stay put when that happens; a company's legal reviewer needs to see that the assessment changed.
The `licensing_id` serves the second need without breaking the first.

## Considered Options

1. Three parts: `content`, `licensing`, and `context`, with `content` kept pure by five rules (chosen).
2. Licensing inside `content`, with reason codes in place of prose and a registry digest.
3. Licenses computed on demand and never stored.
4. The plan's example, with its volatility documented.
5. Hashing a normalized form of each response.

## Decision Outcome

Chosen option: three parts, with `content` kept pure.
It is the only option under which the snapshot ID changes exactly when the data changes, while the lock still records a license assessment for every row and the evidence of what was fetched.

### Rules

- Beside `lock_version`, a lock has three parts:
    - `content` is the identity of the data, and `snapshot_id` is the SHA-256 of its RFC 8785 text.
      It holds the recipe's name, the parent snapshot IDs of a derived lock, each source with its pin and its normalized selection ([ADR 0024](0024-selection-recorded-in-the-lock.md)), and the pinned artifacts.
      A selection restricted by license label also holds the version of the license registry it was resolved against, so for that selection a registry change is a change of `content`.
      For each record set it holds the record count, the tier ([ADR 0026](0026-as-of-tiers.md)), the schema hash, the data root ([ADR 0023](0023-record-set-root-merkle-tree.md)), and the transform that produced it.
    - `licensing` is the license assessment, and `licensing_id` is the SHA-256 of its RFC 8785 text.
      It holds the license registry's version and SHA-256, and each record set's license root and license counts.
      It also holds one verdict with reason codes, for redistribution of the whole set as one merged dataset ([ADR 0030](0030-license-engine.md)).
    - `context` holds what differs between rebuilds, and no ID covers it.
      It holds the creation time, the tool version, the environment, and the name, row count, and SHA-256 of the retrieval manifest.
- Both IDs are computed over the parsed JSON of the lockfile, never over a model dump ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).
- `content` is pure, by five rules:
    1. Each adapter classifies every artifact as `pinned`, when upstream addresses those exact bytes durably, as with a release file, or as `observed`, as with an API response or a file list.
       Only pinned artifacts appear in `content`.
    2. `content` holds no run timestamp, URL, host, path, tool version, batch size, or value derived from the clock.
       Dates that the recipe states, such as `as_of` and the bounds of a window, are data and stay.
    3. Every array in `content` is sorted by a key that the specification names.
    4. Values are normalized before they enter `content`: IDs in canonical form, and `as_of` resolved to the release it selects.
    5. Per-request retrievals go to a retrieval manifest file in the snapshot directory.
- Two locks, or two summaries of locks, with one `snapshot_id` and different contents are an integrity failure, `lock.snapshot_id_mismatch`, with the integrity exit code 4 ([ADR 0013](0013-exit-codes-and-error-model.md)); the same holds for `licensing_id`.

### Consequences

- Good: a license-only change gives the same snapshot ID and a different `licensing_id`, and `diff` reports it that way.
  A test locks one fixture under each of two registries and expects one `snapshot_id` and two `licensing_id` values.
- Bad: a selection restricted by license label is the exception, because the registry decides which records it selects; a new registry version gives it a new snapshot ID even where its records do not change.
- Good: observed bytes remain as evidence, and as the inputs of a bundle that rebuilds records from raw responses ([ADR 0038](0038-bundle-verification.md)).
  They need no place in the ID, because the root in `content` authenticates the records derived from them.
- Neutral: a PubChem bulk file is `observed`, because the National Center for Biotechnology Information (NCBI) rewrites those files in place and its dated copies expire.
- Good: tests check that a fake clock set to two dates gives identical `content`, and that shuffling source order, ID order, and batch size gives one snapshot ID.
- Good: a bundle records both IDs, and a derivation that filters by license names the license root it used ([ADR 0027](0027-derivation-records.md)).
- Good: two locks with one `snapshot_id` and different contents are an integrity failure, `lock.snapshot_id_mismatch`, and the same holds for `licensing_id`.
- Bad: a reader must understand two IDs, and a citation that gives only the snapshot ID says nothing about the license assessment in force.
- Bad: nothing in the lock authenticates `context`; neither ID detects a changed creation time or tool version.
  That gap is intended, and it leaves `context` a record, not evidence, unless the lockfile as a whole is signed.
- Risk: an adapter that classifies an artifact as `pinned` when upstream later rewrites it would make a lock impossible to rebuild.
  We would notice when a rebuild finds a different `content_sha256` for a pinned artifact.

### Confirmation

- `src/provsnap/_core/lock.py` defines the three parts, and `src/provsnap/_core/reader.py` reads a lock and checks that `snapshot_id` and `licensing_id` are the digests of the parsed `content` and `licensing` before any other value is used.
- `tests/property/test_core_lock.py` checks that any order of a recipe gives one snapshot ID, that any `context` leaves both IDs unchanged, and that a change to one leaf of `content` changes the snapshot ID.
- A test that locks a label-restricted selection under two registry versions, and expects two snapshot IDs, arrives with the PubChem adapter; the lock specification draft will be revised to hold the registry version in such a selection.
- `tests/unit/core/test_diffing.py` checks that a registry change is a license-only change, and `tests/oracle/test_verifier.py` checks with the independent verifier that a changed license moves only the licensing side ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- The specification's sensitivity rules and vectors fix which fields each ID covers ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).

## Pros and Cons of the Options

### Three Parts, with `content` Kept Pure

`content`, `licensing`, and `context`, each with its stated role, and five rules that keep `content` free of rebuild-dependent values.

- Good, because the snapshot ID depends only on the data, so two stores that lock the same recipe on the same upstream state get one ID.
- Good, because a license-only change is visible as a different `licensing_id`.
- Good, because the lock still records a license assessment for every row, and the observed bytes stay as evidence.
- Bad, because adapters must classify every artifact, and a wrong class is a defect that only a later rebuild reveals.
- Bad, because the retrieval manifest is a second file that a bundle must carry.

### Licensing Inside `content`

Keep the license assessment in `content`, with reason codes in place of prose and a registry digest.

- Good, because one ID would cover everything a user might care about.
- Bad, because every registry edit would then be a data-affecting change that alters the snapshot IDs of unchanged data.

### Licenses Computed on Demand and Never Stored

Store no license assessment; compute it whenever it is needed.

- Good, because the lock would be smaller and the ID would not depend on licenses.
- Bad, because the lock would then no longer account for the license of every row.

### The Plan's Example, with Its Volatility Documented

Keep the original lock layout and document which values change between rebuilds.

- Good, because it needs no redesign.
- Bad, because two stores locking the same RCSB or PubChem recipe would then get different IDs by construction.

### Hashing a Normalized Form of Each Response

Keep responses in the ID after normalizing them, removing fields such as `query_id`.

- Good, because the ID would cover the responses themselves.
- Bad, because it would add a second canonicalization for no gain, since the records already capture what was parsed.
- Bad, because the normalization would differ per provider and per API, and IPFS shows how a hash of structured bytes changes with structure the user never sees ([IPFS CIDs](https://docs.ipfs.tech/concepts/content-addressing/)).

## Open Questions and Further Research

- Which upstream files can be classified as `pinned`?
  The class rests on how long a provider keeps a file at one address and whether it ever rewrites it.
  A survey of the retention and rewrite policies of the RCSB, wwPDB, EMBL-EBI, and NCBI download areas, with citations, would confirm or correct each adapter's classes.
  (research priority: high)
- Should `context` be authenticated by signing the whole lockfile, for example as a Sigstore bundle ([Sigstore bundle](https://docs.sigstore.dev/about/bundle/)) or as an in-toto Statement whose subject is the lockfile's digest ([in-toto Statement](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md))?
  Signing would make the creation time and tool version evidence rather than a record, which matters to anyone who checks a lock long after it was made.
  (research priority: medium)
- Should the licensing part be published as an attestation predicate, so that tools outside provsnap can consume a license assessment tied to a snapshot ID?
  (research priority: medium)
- Do the people who cite datasets understand a pair of IDs?
  A short study with journal data editors and with a few labs would show whether papers should cite the snapshot ID alone, or both IDs.
  (research priority: medium)
- When a label-restricted selection records the registry version in `content`, should the `licensing` part of the same lock be required to use that version?
  Two registry versions in one lock would let its selection and its assessment disagree; the lock specification's revision for label restrictions would settle it ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
  (research priority: medium)
- The format of the retrieval manifest is not yet specified: the lock records only its name, row count, and SHA-256.
  Its columns and its encoding wait for the store and bundle work ([ADR 0037](0037-store-and-catalog-consistency.md), [ADR 0038](0038-bundle-verification.md)).
  (research priority: low)

## Related Decisions

- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): JSON-native lock fields, and IDs over the parsed file.
- [ADR 0013](0013-exit-codes-and-error-model.md): the integrity exit code for an ID mismatch.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification that defines each part field by field.
- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON, over which both IDs are computed.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the data root in `content`.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the normalized selection in `content`.
- [ADR 0026](0026-as-of-tiers.md): the tier of each record set.
- [ADR 0027](0027-derivation-records.md): derivations that name the license root they used.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of.
- [ADR 0030](0030-license-engine.md): the license engine that fills `licensing`.

## References

1. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785).
   A.
   Rundgren, B.
   Jordan, S.
   Erdtman, June 2020.
   Accessed 2026-11-28.
2. [Git Internals: Git Objects](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects).
   Scott Chacon and Ben Straub, Pro Git, second edition.
   Accessed 2026-11-28.
3. [OCI Content Descriptors](https://github.com/opencontainers/image-spec/blob/main/descriptor.md).
   Open Container Initiative, image-spec main branch.
   Accessed 2026-11-28.
4. [OCI Image Manifest Specification](https://github.com/opencontainers/image-spec/blob/main/manifest.md).
   Open Container Initiative, image-spec main branch.
   Accessed 2026-11-28.
5. [OCI Image Configuration](https://github.com/opencontainers/image-spec/blob/main/config.md).
   Open Container Initiative, image-spec main branch.
   Accessed 2026-11-28.
6. [in-toto Attestation Framework: Statement layer specification](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md).
   in-toto project, v1.
   Accessed 2026-11-28.
7. [SLSA Build Provenance](https://slsa.dev/spec/v1.1/provenance).
   OpenSSF SLSA project, v1.1.
   Accessed 2026-11-28.
8. [Sigstore Bundle Format](https://docs.sigstore.dev/about/bundle/).
   Sigstore project, version 0.3.2.
   Accessed 2026-11-28.
9. [Content Identifiers (CIDs)](https://docs.ipfs.tech/concepts/content-addressing/).
   IPFS documentation.
   Accessed 2026-11-28.
10. [package-lock.json](https://docs.npmjs.com/cli/configuring-npm/package-lock-json).
    npm documentation.
    Accessed 2026-11-28.
11. [Reproducible Builds, SOURCE_DATE_EPOCH](https://reproducible-builds.org/docs/source-date-epoch/).
    Reproducible Builds project.
    Accessed 2026-11-28.
