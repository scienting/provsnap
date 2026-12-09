# ADR 0038: Bundles and Their Verification

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

A bundle packs a lock with the bytes whose licenses allow them to travel.
It carries the full index of every record set it includes, so that a recipient can recompute each root and check every bundled row against it, even when only some rows travel.
`sync --from` stages a bundle in `tmp/`, verifies it against the lock, and only then admits it to the store; a mismatch is an integrity failure, and a partial record set passes only when the user asks for partial data.
We chose this because three statements of our first design could not all hold: a subset of rows cannot be checked against a root computed over all rows, so without the index a bundler could add or drop rows unnoticed.

## Context and Problem Statement

A bundle packs a lock with the bytes it pins, so that someone else can rebuild the snapshot without the provider ([ADR 0003](0003-provsnap-hosts-nothing.md)).
It carries bytes only where each record's license allows, and each record set travels in one of three modes:

- `from_raw`: the raw files travel, and the recipient runs the transform again offline.
- `rows_only`: only the rows whose license allows it travel, as Parquet, as for PubChem annotations, where one response mixes sources under different licenses.
- `by_reference`: nothing travels, and the recipient fetches from the provider's archive, as for ChEMBL.

Three statements of our first design could not all hold:

- `sync --from` was to hash every blob and row again and check it against the lock.
  A `rows_only` record set in a bundle holds a subset of rows, and a subset cannot be checked against a root computed over every row, so a bundler could add or drop rows unnoticed.
- A bundle was to rebuild the Protein Data Bank (PDB) and PubChem record sets with every root hash matching.
  PubChem annotations travel `rows_only` and leave out restricted rows, so their root cannot match.
- A `from_raw` record set needs the list of raw responses to feed its transform, and that list lives in the retrieval manifest outside the lock.

The first of those statements turns on what a root is.
A record-set root is an [RFC 6962](https://www.rfc-editor.org/rfc/rfc6962.txt) Merkle tree over the record hashes, ordered by `_id` ([ADR 0023](0023-record-set-root-merkle-tree.md)).
The index of a record set is the table from which its leaves are built: identifiers, record hashes, dates with their precision, and license IDs.
A recipient can recompute both the data root and the license root from the index alone, and then test whether each bundled row's hash is one of the leaves.

Unpacking a bundle from someone else is also a security boundary.
Snyk's [Zip Slip research](https://security.snyk.io/research/zip-slip-vulnerability) describes "a widespread arbitrary file overwrite critical vulnerability" in which an archive "holds directory traversal filenames", such as `../../evil.sh`, affecting "numerous archive formats", including `tar`, `jar`, `war`, `cpio`, `apk`, `rar`, and `7z`.
Python's own `tarfile` had this flaw for years ([CVE-2007-4559](https://nvd.nist.gov/vuln/detail/CVE-2007-4559), in the Common Vulnerabilities and Exposures list).
Python Enhancement Proposal [PEP 706](https://peps.python.org/pep-0706/) explains why extraction filters were added: "When unpacking a data bundle, it's much more important that the unpacking will not have unintended consequences".

## Decision Drivers

- Nothing enters the store from a bundle unless it matches the lock.
- A bundler cannot add, drop, or alter a row of a partial record set without detection.
- Nothing travels that its license forbids, and every omission is stated.
- A recipient can tell, before relying on the data, whether a record set arrived whole or in part.
- A pipeline cannot proceed on partial data by accident.
- The snapshot ID does not depend on whether, how, or by whom a snapshot was bundled.
- A bundle from an untrusted sender cannot write outside the staging area.

## Prior Art and Market

[BagIt](https://www.rfc-editor.org/rfc/rfc8493.txt) (RFC 8493, 2018) is "a set of hierarchical file layout conventions for storage and transfer of arbitrary digital content".
It distinguishes a *complete* bag, which "contains every element required by this document, every payload file listed in a manifest", from a *valid* bag, "A complete bag where every checksum in every manifest has been successfully verified".
Its fetch file "allows a bag to be transmitted with 'holes' in it", each line naming a URL, a length, and the payload path it fills.
The specification adds that "Every file listed in the fetch file MUST be listed in every payload manifest".
Its security section says implementers "MUST ensure that files outside the bag directory structure are not accessed", warns of paths beginning with `/`, `..`, or `~username`, and states that manifests are "not designed to be secure against active attacks".
The Library of Congress's [`bagit-python`](https://github.com/LibraryOfCongress/bagit-python) validates bags and separates a full checksum check from a `--fast` check of sizes and counts.

The Open Container Initiative (OCI) defines an [OCI image layout](https://github.com/opencontainers/image-spec/blob/main/image-layout.md) as a directory with an `oci-layout` marker, an `index.json` entry point, and `blobs/<alg>/<encoded>`, where "The content of `blobs/<alg>/<encoded>` MUST match the digest".
It "MAY be used in a variety of different transport mechanisms: archive formats (e.g. tar, zip)".
Its "blobs directory MAY be missing referenced blobs, in which case the missing blobs SHOULD be fulfilled by an external blob store", which is the same shape as our `by_reference` mode.
The [descriptor specification](https://github.com/opencontainers/image-spec/blob/main/descriptor.md) requires SHA-256 verification.

[RO-Crate 1.2](https://www.researchobject.org/ro-crate/specification/1.2/) packages research data with JSON-LD metadata.
An [attached crate](https://www.researchobject.org/ro-crate/specification/1.2/structure.html) is a directory or zip whose files are "present in the RO-Crate or available online as Web-based Data Entities", and a detached crate is metadata alone.
Its [data entity rules](https://www.researchobject.org/ro-crate/specification/1.2/data-entities.html) say web-based entities matter "where a file can't be included in the RO-Crate Root because of licensing concerns, large data sizes, privacy", and its [implementation notes](https://www.researchobject.org/ro-crate/specification/1.2/appendix/implementation-notes.html) recommend combining it with BagIt for checksums.
The same notes warn that "The BagIt manifest is intended to detect 'bit rot' and accidental damage, it does not provide proof the RO-Crate has not been deliberately tampered with".

A [Data Package](https://datapackage.org/standard/data-package/) can hold "Files bundled locally with the package descriptor" or "Remote resources, referenced by URL", and each [resource](https://datapackage.org/standard/data-resource/) may carry a `hash` and its own `licenses`.
Its [glossary](https://datapackage.org/standard/glossary/) forbids absolute paths and `../` "to avoid security vulnerabilities", and its [security page](https://datapackage.org/standard/security/) recommends limiting "the kind of Resource pointers you allow on your machines if you accept Data Packages from third party sources".

[Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html) lets each file object carry a `sha256`, and "recommends not to specify checksum on files which are expected to be updated in the future".
[Zenodo](https://help.zenodo.org/docs/deposit/about-records/), where many researchers would deposit a bundle, makes files immutable once a record is published.

A tar archive "consists of a series of file entries terminated by an end-of-archive entry", and "Archives are permitted to have more than one member with the same member name" ([GNU tar](https://www.gnu.org/software/tar/manual/html_node/Standard.html)).
The default tar extraction filter has been `data` since Python 3.14, and it "disallows some dangerous features such as links to absolute paths or paths outside of the destination" ([`tarfile`](https://docs.python.org/3/library/tarfile.html#extraction-filters)).
The same documentation says "None of the available filters blocks all dangerous archive features", and advises extracting "to a new temporary directory".
A zip file ends with a central directory that records each member's offset ([PKWARE's APPNOTE](https://pkware.cachefly.net/webdocs/casestudies/APPNOTE.TXT)), and member names "MUST NOT contain a drive or device letter, or a leading slash", and the format does not forbid `..`.
Python's [`zipfile`](https://docs.python.org/3/library/zipfile.html) rewrites absolute paths and removes `..` components instead of rejecting them.

| Format | Integrity | Partial content | Licenses | Tamper resistance |
| --- | --- | --- | --- | --- |
| BagIt | Per-file manifests, SHA-256 or SHA-512 | `fetch.txt` holes, listed in every manifest | Free-form tag files | None against active attacks |
| OCI image layout | Path is the digest | Referenced blobs may be missing, fetched from an external store | Not stated in the pages we read | Not stated in the pages we read |
| RO-Crate | Through BagIt | Web-based data entities; `#` entities for files left out on purpose | `license` property | None by itself; signing suggested |
| Frictionless Data Package | Optional `hash` per resource | Remote resources by URL | `licenses` per package and resource | Not stated in the pages we read |
| Croissant | Optional `sha256` per file | Files referenced by URL | `license` per dataset | Not stated in the pages we read |
| provsnap bundle | Every blob and row against the lock; partial record sets against their full index | `bundle.json` lists every omission with license and reason | Export gate, `ATTRIBUTION.md`, `LICENSES/` | The lock's snapshot ID, if the recipient has it from elsewhere |

BagIt and OCI let content be missing and verify only what is present against its own manifest; neither can tell a recipient that a row was added to or removed from a subset.
A Merkle index of the whole record set can.

We expect three groups to need a recipient to verify what arrived without trusting the sender.
They are researchers who deposit a dataset alongside a paper; reviewers and benchmark organizers who must check it; and companies that hand a dataset to a client or a regulator.
We expect data publishers to care that the bundle does not redistribute what their licenses forbid.

## Considered Options

1. A bundle that carries the full index of every record set, a manifest of modes and omissions, and staged verification against the lock (chosen).
2. Bundles of complete record sets only.
3. Per-row inclusion proofs in place of the index.

## Decision Outcome

We chose option 1.
The full index is a single addition that allows complete and partial record sets alike to be checked.
The recipient recomputes the roots from it and tests membership of each bundled row.
It then checks that every leaf the index holds is either bundled or covered by an omission that `bundle.json` records with its license and reason, so an added, dropped, or altered row is caught.
`bundle.json` tells the recipient what arrived, what did not, and why.
Staging in `tmp/` and verifying before admission keeps anything unverified out of the store, and the exit codes make partial data a choice, not an accident.

### Rules

- A bundle holds `snapshot.lock`, `recipe.toml`, `bundle.json`, `blobs/`, `tables/`, `ATTRIBUTION.md`, and `LICENSES/`.
- A bundle carries the full index of every record set it includes, whether complete or partial ([ADR 0023](0023-record-set-root-merkle-tree.md)).
  The recipient recomputes both roots from the index, and then checks that each bundled row's hash appears in it.
- `bundle.json` states the mode of each record set, and whether the record set is complete.
  It also records the snapshot ID and the licensing ID ([ADR 0017](0017-lock-in-three-parts.md)).
- `bundle.json` lists every omitted file or row count with its license and the reason, so a recipient knows what must still be fetched.
- A `from_raw` record set carries the rows of the retrieval manifest that it needs.
- `sync --from` stages the bundle's contents in `tmp/`, verifies them, and only then admits them to the store.
- A bundled blob or row that does not match the lock is an integrity failure, exit 4 ([ADR 0026](0026-as-of-tiers.md)).
- For a partial record set, `sync` reports "verified, partial: n of m rows".
  It exits 0 only with `--allow-partial`, and 5 otherwise.
- The export gate runs on every bundle.
  Unverified records and records whose license forbids redistribution never travel, and noncommercial records travel only when the user opts in for a deposit that is itself noncommercial.
- `bundle` never refuses outright: it packs what may travel and records each omission.
  It exits 3 only when told to include a gated record.
- Bundling does not change the snapshot ID: the lock is identical with or without a bundle.

### Consequences

- Good: every record set that a bundle carries whole reproduces its root, every partial record set verifies row by row against its index, and nothing else is admitted.
  That is the acceptance criterion for bundles.
- Good: a bundler cannot add, drop, or alter a row of a partial record set without detection, as long as the recipient trusts the lock's snapshot ID.
- Good: a pipeline that runs `sync` on a partial bundle stops unless it asks for partial data.
- Good: a recipient learns from `bundle.json` what is missing and under which license, much as BagIt's fetch file tells a recipient what to download.
- Bad: a bundle carries an index of every included record set, which costs space.
  By our prototype's measurement, the packed 32-byte digests of 24.5 million rows, about the size of the activity table of ChEMBL 37, alone take about 0.78 gigabytes, before identifiers, dates, and license IDs.
- Bad: an index holds identifiers, hashes, dates, and license IDs, not restricted content, so we read it as able to travel when rows cannot.
  That reading has not been reviewed by counsel.
- Risk: the bundle carries its own lock, so a bundle verifies against the lock it brought.
  A sender who replaced both the data and the lock would produce a bundle that verifies and has a different snapshot ID.
  A recipient who checks the snapshot ID against the one cited in a paper or a contract would notice.
  RO-Crate's notes and BagIt's security section both say that checksums inside a package cannot detect such a replacement.
- Risk: unpacking an archive from an untrusted sender can write outside the staging area if member paths are not checked, as Zip Slip and CVE-2007-4559 show.
  We have already decided the main case: paths inside a bundle are derived from digests in the lock, never from strings in `bundle.json`, and files are opened with `O_NOFOLLOW` and must be regular files.
  The archive container's own member checks, and its size and count limits, are still open.
- Risk: Parquet from a bundle is parsed before it can be verified, so a malformed table reaches the Parquet reader before its rows are checked against the index.

### Confirmation

Round-trip tests add a fabricated row, drop a row, and alter a row in a `rows_only` bundle, and expect each to be rejected with the file named.
These tests arrive with the bundle code; none exists yet.

## Pros and Cons of the Options

### The Full Index, a Manifest, and Staged Verification

Each included record set travels with its complete index, `bundle.json` records modes and omissions, and `sync --from` verifies in `tmp/` before admitting anything.

- Good, because one structure, the index, verifies complete and partial record sets alike.
- Good, because the index is the same data the lock's root was computed from, so no second proof format is needed.
- Good, because omissions are explicit, in the spirit of BagIt's fetch file and RO-Crate's web-based entities.
- Bad, because the index is larger than the rows for a small partial record set drawn from a large one.
- Bad, because an index of a restricted record set still travels, and whether it may is a legal question.

### Bundles of Complete Record Sets Only

A bundle would carry a record set only if every row could travel.

- Good, because every bundled record set would reproduce its root, and verification would need no index.
- Bad, because PubChem annotations could then never travel, which defeats the `rows_only` mode.
- Bad, because any record set with one restricted row would become `by_reference`, pushing recipients back to the provider.

### Per-Row Inclusion Proofs in Place of the Index

Each bundled row would carry an RFC 6962 audit path, "the shortest list of additional nodes in the Merkle Tree required to compute the Merkle Tree Hash for that tree".

- Good, because a proof reveals nothing about the omitted rows beyond node hashes.
- Good, because the RFC 6962 tree of the record-set root already supports such proofs.
- Bad, because the proofs are larger than the index once more than a small fraction of rows travel: each proof is up to about `log2(n)` hashes per row.
- Bad, because proofs show that a row belongs, not that no row was dropped; a recipient would still need the count and positions to detect omissions.
- Bad, because they need more code than the index for provsnap 0.1.

## Open Questions and Further Research

- May an index of a restricted record set travel when its rows may not?
  We read identifiers, hashes, dates, and license IDs as not restricted content.
  That reading has not been reviewed by counsel, and the answer may differ by license, for example where an identifier list is itself a protected selection.
  A legal opinion on the licenses of our provsnap 0.1 sources would settle it.
  (research priority: high)
- What container does a bundle use: a directory, tar, or zip?
  The record fixes the contents, not the container; OCI layouts travel as either, and the electronic lab notebook (ELN) format ships RO-Crates as zip ([RO-Crate implementation notes](https://www.researchobject.org/ro-crate/specification/1.2/appendix/implementation-notes.html)).
  Tar has no index and allows duplicate names; zip has a central directory that allows reading one member without scanning the archive.
  (research priority: medium)
- What member checks and limits does `sync --from` apply when it unpacks a bundle's archive container?
  The decided rule is that paths come from digests in the lock, never from `bundle.json`, and that files are opened with `O_NOFOLLOW` and must be regular.
  What remains open is how the container's own member names are checked and how many members and bytes it may hold.
  BagIt requires that "files outside the bag directory structure are not accessed", Python's filters are not complete by their own documentation, and Frictionless bans absolute and parent paths.
  An allowlist of names may be simpler than general sanitizing, because every member name in a bundle has a fixed form, under `blobs/sha256/<hash>`, `tables/`, or a fixed filename; a hostile-archive test suite would confirm that choice.

    (research priority: high)

- Should a bundle also be readable as a BagIt bag or an RO-Crate, so that repositories and archives can validate it with their own tools?
  Adding `bagit.txt` and manifests, or an `ro-crate-metadata.json`, would let a repository's checks run on a provsnap bundle, though BagIt keeps its payload under `data/` ([RO-Crate implementation notes](https://www.researchobject.org/ro-crate/specification/1.2/appendix/implementation-notes.html)), which our `blobs/` and `tables/` layout would have to fit.
  Such metadata would not replace verification against the lock.
  (research priority: medium)
- How does a recipient obtain a trusted snapshot ID for a bundle?
  The lock travels inside the bundle, so trust rests on an ID cited elsewhere or on a signature.
  Signing the lock is planned separately and is outside this record.
  (research priority: medium)
- How large are bundles in practice, and how large are their indexes?
  We estimate megabytes to a few gigabytes for snapshots built from ID lists, an estimate that still needs measuring on real recipes.
  (research priority: low)

## Related Decisions

- [ADR 0003](0003-provsnap-hosts-nothing.md): provsnap hosts nothing, so bundles are how bytes travel.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes 3, 4, and 5 that `bundle` and `sync` use.
- [ADR 0017](0017-lock-in-three-parts.md): the snapshot ID and the licensing ID that `bundle.json` records.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set root and the index that a bundle carries.
- [ADR 0026](0026-as-of-tiers.md): the outcomes of `sync`, including integrity failure for bytes from a bundle.
- [ADR 0030](0030-license-engine.md): the license engine behind the export gate.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store and `tmp/`, where bundles are staged.

## References

1. [RFC 6962: Certificate Transparency](https://www.rfc-editor.org/rfc/rfc6962.txt).
   B.
   Laurie, A.
   Langley, E.
   Kasper, IETF, June 2013.
   Accessed 2026-11-28.
2. [Zip Slip Vulnerability](https://security.snyk.io/research/zip-slip-vulnerability).
   Snyk, disclosed June 5, 2018.
   Accessed 2026-11-28.
3. [CVE-2007-4559](https://nvd.nist.gov/vuln/detail/CVE-2007-4559).
   NIST National Vulnerability Database, published 2007-08-28, modified 2026-06-16.
   Accessed 2026-11-28.
4. [PEP 706: Filter for tarfile.extractall](https://peps.python.org/pep-0706/).
   Petr Viktorin, Python Software Foundation, created February 9, 2023; final for Python 3.12.
   Accessed 2026-11-28.
5. [RFC 8493: The BagIt File Packaging Format (V1.0)](https://www.rfc-editor.org/rfc/rfc8493.txt).
   J.
   Kunze et al., RFC Editor, October 2018.
   Accessed 2026-11-28.
6. [bagit-python](https://github.com/LibraryOfCongress/bagit-python).
   Library of Congress, GitHub repository.
   Accessed 2026-11-28.
7. [OCI Image Layout Specification](https://github.com/opencontainers/image-spec/blob/main/image-layout.md).
   Open Container Initiative, main branch.
   Accessed 2026-11-28.
8. [OCI Content Descriptors](https://github.com/opencontainers/image-spec/blob/main/descriptor.md).
   Open Container Initiative, main branch.
   Accessed 2026-11-28.
9. [RO-Crate Metadata Specification 1.2](https://www.researchobject.org/ro-crate/specification/1.2/).
   RO-Crate community, June 4, 2025.
   Accessed 2026-11-28.
10. [RO-Crate 1.2: RO-Crate Structure](https://www.researchobject.org/ro-crate/specification/1.2/structure.html).
    RO-Crate community.
    Accessed 2026-11-28.
11. [RO-Crate 1.2: Data Entities](https://www.researchobject.org/ro-crate/specification/1.2/data-entities.html).
    RO-Crate community.
    Accessed 2026-11-28.
12. [RO-Crate 1.2: Implementation Notes](https://www.researchobject.org/ro-crate/specification/1.2/appendix/implementation-notes.html).
    RO-Crate community.
    Accessed 2026-11-28.
13. [Data Package](https://datapackage.org/standard/data-package/).
    Data Package Standard, version 2.
    Accessed 2026-11-28.
14. [Data Resource](https://datapackage.org/standard/data-resource/).
    Data Package Standard, version 2.
    Accessed 2026-11-28.
15. [Glossary](https://datapackage.org/standard/glossary/).
    Data Package Standard, version 2, updated August 25, 2026.
    Accessed 2026-11-28.
16. [Security](https://datapackage.org/standard/security/).
    Data Package Standard, version 2, updated August 25, 2026.
    Accessed 2026-11-28.
17. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, January 29, 2026.
    Accessed 2026-11-28.
18. [About Records](https://help.zenodo.org/docs/deposit/about-records/).
    Zenodo, CERN, undated.
    Accessed 2026-11-28.
19. [Basic Tar Format](https://www.gnu.org/software/tar/manual/html_node/Standard.html).
    GNU tar manual, version 1.35.90.
    Accessed 2026-11-28.
20. [APPNOTE.TXT: .ZIP File Format Specification](https://pkware.cachefly.net/webdocs/casestudies/APPNOTE.TXT).
    PKWARE, version 6.3.10, November 1, 2022.
    Accessed 2026-11-28.
21. [tarfile: Extraction Filters](https://docs.python.org/3/library/tarfile.html#extraction-filters).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
22. [zipfile: Work with ZIP Archives](https://docs.python.org/3/library/zipfile.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
