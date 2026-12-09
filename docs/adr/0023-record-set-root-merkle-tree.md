# ADR 0023: The Record-Set Root as an RFC 6962 Merkle Tree

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

A record set's data root is the Merkle Tree Hash of RFC 6962, section 2.1, with SHA-256, over one leaf per record, with the leaves ordered by `_id`, and its license root is the same tree over `[_id, _license]` leaves.
A record set's index, the table of `_id`, `_record_sha256`, `_public_on`, `_public_precision`, and `_license`, is enough to recompute both roots, and tables are stored under a record-set digest that also covers the schema hash.
We fixed the construction before the first release because any later change would change every root and every snapshot ID.
A published tree with public test vectors also makes proofs of inclusion possible later without changing a hash.
Ordering the leaves by `_id` makes proofs of absence possible as well, provided the order is checked (see Open Questions and Further Research).

## Context and Problem Statement

A record set's data root, `root_sha256`, binds all its records into one value in `content` ([ADR 0017](0017-lock-in-three-parts.md)).
The design plan defined it as "the hash of its sorted record hashes", which left the encoding open: raw bytes or hex text, the separators, and the empty set.
It also said that a Merkle tree for membership proofs could replace the flat hash later without changing the lock schema.
That holds for the field's name and fails for every value, because a new construction changes every root and every snapshot ID.
The release plan commits to Merkle roots with membership proofs in 0.3.
A change of construction after the first release would change every hash, so the construction is fixed before it.
Two more problems sat beside the root:

- A bundle may carry only some rows of a record set, and a subset cannot be checked against a root of every row unless the recipient has every leaf.
- Tables were to be stored under their root, so two record sets with the same records and different schemas or license columns would collide.

Our answer is a published construction: the Merkle Tree Hash of RFC 6962, with public test vectors.
RFC 6962 is Experimental and has been obsoleted by RFC 9162, which keeps the same construction with the hash function as a parameter and SHA-256 as its only registered value ([RFC 9162](https://www.rfc-editor.org/rfc/rfc9162.txt), sections 2.1.1 and 10.2.1).
The construction hashes an empty list to `SHA-256()`, a single leaf to `SHA-256(0x00 || d(0))`, and a longer list by splitting it at "the largest power of two smaller than n" and hashing `0x01` with the two subtree hashes ([RFC 6962](https://www.rfc-editor.org/rfc/rfc6962.txt), section 2.1).
The RFC notes that "the hash calculations for leaves and nodes differ" and that "This domain separation is required to give second preimage resistance".
It also notes that the tree's "shape is uniquely determined by the number of leaves".

The transparency-dev Merkle library publishes the RFC 6962 roots for trees of zero to eight leaves ([the `transparency-dev/merkle` test constants](https://raw.githubusercontent.com/transparency-dev/merkle/main/testonly/constants.go)).
A 30-line prototype on 2026-11-27 reproduced the Certificate Transparency reference root for eight leaves.
The tree costs about 51 seconds for a ChEMBL table of 24.5 million leaves in pure Python, measured on 2 million leaves and scaled, against 3 seconds for a flat hash.

## Decision Drivers

- The construction must be fixed byte for byte before 0.1, because changing it later changes every snapshot ID.
- Row order, batch size, and file layout must never change a root.
- A recipient of part of a record set must be able to check each row it received.
- Proofs that a record is in a lock, and that a record is not, must be possible later without a new lock version.
- A change of license must not change the data root.
- The construction must be published, with test vectors, so a third party can verify it without our code.
- The cost on the largest table must stay reasonable.

## Prior Art and Market

The Merkle trees in the table below differ in how leaves are ordered, how odd counts are handled, and whether leaves and inner nodes are hashed differently.

| System | Leaves and order | Odd counts | Leaf and node separation | Proofs |
| --- | --- | --- | --- | --- |
| RFC 6962 and RFC 9162 | Entries in log order | Split at the largest power of two; nothing duplicated | `0x00` for leaves, `0x01` for nodes | Inclusion ("audit path") and consistency ([RFC 6962](https://www.rfc-editor.org/rfc/rfc6962.txt), sections 2.1.1 and 2.1.2) |
| Trillian | Log entries, "filled up from the left" | As RFC 6962 | As RFC 6962 | Inclusion and consistency; the experimental map was removed in v1.3.13 ([Trillian](https://raw.githubusercontent.com/google/trillian/master/CHANGELOG.md)) |
| Sigsum | Signed checksums, append only | As RFC 6962 | "`H(0x00 \| tree_leaf)`" | Inclusion and consistency ([Sigsum log protocol](https://git.glasklar.is/sigsum/project/documentation/-/raw/main/log.md)) |
| Bitcoin | Transactions in block order | The last hash is duplicated | None | Inclusion ([Bitcoin Core `merkle.cpp`](https://raw.githubusercontent.com/bitcoin/bitcoin/master/src/consensus/merkle.cpp)) |
| OpenZeppelin `merkle-tree` | Leaves sorted by hash ([OpenZeppelin `merkle-tree` README](https://raw.githubusercontent.com/OpenZeppelin/merkle-tree/master/README.md)) | Not applicable to its proofs | Leaves "double-hashed" ([OpenZeppelin `merkle-tree` README](https://raw.githubusercontent.com/OpenZeppelin/merkle-tree/master/README.md)) | Inclusion |
| Git | Tree entries sorted by name | Not applicable (one node per directory) | A type header on every object ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)) | None as such |
| IPFS | Chunks of a file in a DAG (directed acyclic graph) | Not applicable | Not stated in the documentation we read | The CID (content identifier) depends on "Chunk size", "DAG layout", and "Codec" ([IPFS documentation](https://docs.ipfs.tech/concepts/content-addressing/)) |
| Dolt Prolly trees | Rows sorted by key, cut by content-defined boundaries | Not applicable | Not stated in the documentation we read | "No matter which order you insert, update, or delete values, the Prolly tree is the same" ([Dolt](https://docs.dolthub.com/architecture/storage-engine/prolly-tree)) |
| provsnap | One leaf per record, sorted by `_id` | As RFC 6962 | As RFC 6962 | None in 0.1; inclusion and absence later |

Points that bear on our choices:

- Duplicating the last leaf is a known flaw.
  Bitcoin Core's own source warns anyone designing a new system with Merkle trees that its algorithm "has a serious flaw related to duplicate txids, resulting in a vulnerability (CVE-2012-2459)" ([Bitcoin Core `merkle.cpp`](https://raw.githubusercontent.com/bitcoin/bitcoin/master/src/consensus/merkle.cpp)).
  The flaw is that the last hash at an odd level is duplicated, so "[1,2,3,4,5,6] and [1,2,3,4,5,6,5,6]" give the same root.
  The [NVD entry for CVE-2012-2459](https://services.nvd.nist.gov/rest/json/cves/2.0?cveId=CVE-2012-2459) describes only a denial of service through "unknown behavior", so the mechanism rests on the Bitcoin Core source.
  RFC 6962 splits at a power of two and duplicates nothing.
- Without domain separation, a node can pose as a leaf.
  In a tree that hashes leaves and nodes alike, "we can just pass those two values directly into the Merkle Tree and get the same root hash value back" ([Attacking Merkle Trees With a Second Preimage Attack](https://flawed.net.nz/2018/02/21/attacking-merkle-trees-with-a-second-preimage-attack/), a blog post).
  The post adds that this attack "can occur even if the underlying hash function has no known security weaknesses".
  The fix it gives is "prepending a different byte value for leaf and intermediate nodes (such as 0x00 and 0x01 as in the certificate transparency implementation)".
  OpenZeppelin reaches the same end by double-hashing leaves ([OpenZeppelin `merkle-tree` README](https://raw.githubusercontent.com/OpenZeppelin/merkle-tree/master/README.md)), and its `MerkleProof.sol` warns against "leaf values that are 64 bytes long prior to hashing" otherwise ([OpenZeppelin `MerkleProof.sol`](https://raw.githubusercontent.com/OpenZeppelin/openzeppelin-contracts/master/contracts/utils/cryptography/MerkleProof.sol)).
- A key-sorted tree is what makes absence provable.
  Revocation Transparency proposed proving that an entry "is or is not" in a log with "more traditional Merkle trees where the leaf nodes contain pairs from a sorted list" ([Laurie and Kasper, Revocation Transparency](https://www.links.org/files/RevocationTransparency.pdf)).
  In that design, non-revocation "is shown by showing the pair in the tree that bracket" the certificate that was not revoked.
  Our construction differs: in Revocation Transparency each leaf is a pair of consecutive entries, and "the leaves do not need to be in order", so one inclusion proof shows absence.
  With one leaf per record sorted by `_id`, the bracketing pair is two adjacent leaves, so an absence proof is two inclusion proofs at adjacent indices.
  A tree over record hashes in sorted order would bracket nothing that a reader can name.
  The `_id`-sorted absence proof is sound only under the condition set out in Open Questions and Further Research.
- Trillian dropped its sparse-tree map.
  Trillian removed its experimental map in 2021 and is now "in maintenance mode", recommending Tessera for new logs ([Trillian](https://raw.githubusercontent.com/google/trillian/master/README.md)); the sparse-tree option below weighs that removal.
- Fixed parameters make roots reproducible.
  IPFS warns that "Two identical files can produce different CIDs" when chunking or layout settings differ ([IPFS documentation](https://docs.ipfs.tech/concepts/content-addressing/)).
  Sigsum states that "No cryptographic agility is supported, any changes in algorithms would be handled with a whole version revision" ([Sigsum](https://git.glasklar.is/sigsum/project/documentation/-/raw/main/log.md)).
  Our tree has no parameters beyond the leaf encoding and the order, both fixed here, and a change of either is a new lock version ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).

The use we have in mind is the leakage check that provsnap is built toward.
A model developer who cannot share training data can still show that a test record is not in the training lock, and a reviewer or benchmark organizer wants that shown without receiving the data.
Today that check means exchanging identifier lists or trusting a statement.
Data-versioning tools such as Dolt ([DoltHub, 2024](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/)) and DVC (Data Version Control) ([DVC documentation](https://doc.dvc.org/user-guide/project-structure/internal-files)) hash data for change detection, and none that we know of publishes a proof format for membership in a dataset.

## Considered Options

1. The RFC 6962 tree over leaves `[_id, _record_sha256]` ordered by `_id`, with an index and a record-set digest (chosen).
2. The flat hash, with its encoding specified.
3. The same tree over the record hashes in sorted order.
4. Per-row inclusion proofs in bundles, in place of the index.
5. A sparse Merkle tree keyed by a hash of `_id`.

## Decision Outcome

We chose option 1.
It fixes a published construction before the first release, so the proofs planned for 0.3 need no new lock version, and its key order is what allows proofs of absence as well as inclusion, provided the order is checked.
The index lets a partial bundle be checked row by row, and the record-set digest keeps tables with equal records and different schemas or licenses apart in the store.

### Rules

- The data root is the Merkle Tree Hash of RFC 6962, section 2.1, with SHA-256, over one leaf per record, with the leaves ordered by `_id`.
  Each leaf's data is the RFC 8785 text of the two-element array `[_id, _record_sha256]`.
- The license root, `license_root_sha256` in the `licensing` part ([ADR 0017](0017-lock-in-three-parts.md)), is the same tree over the same order, with leaves `[_id, _license]`.
- The index of a record set is the table of `_id`, `_record_sha256`, `_public_on`, `_public_precision`, and `_license`.
  Both roots and the record count are computable from it, so an index can be checked against a lock without the records, and it adds no field to the lock.
- An index that disagrees with its lock is an integrity failure, `index.lock_mismatch`, with exit code 4 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- The record-set digest is the SHA-256 of the RFC 8785 text of an object that holds the data root, the schema hash ([ADR 0021](0021-schema-hash.md)), and the license root.
  Tables are stored under it, not under the data root.
- Checking identity or dates between two locks needs both indexes, because a lock holds roots, not identifiers.

### Consequences

- Good: row order, batch size, and Parquet layout never change a root.
- Good: proofs that a record is included, and proofs that it is absent, become possible later with no change to any hash.
  A proof of absence can show that a test record is not in a training lock.
- Good: a change of license changes the license root and never the data root.
- Good: a bundle that carries part of a record set also carries its full index, so the recipient can check each row against it ([ADR 0038](0038-bundle-verification.md)).
- Bad: a registry update that changes a license writes a second copy of the table, because the record-set digest covers the license root.
  Open Questions and Further Research asks whether the license columns should move to a side table.
- Bad: the tree's extra cost is noticeable only on a full ChEMBL table, where we estimate, by scaling a measurement on 2 million leaves, about 51 seconds against 3 for a flat hash in pure Python.
- Bad: a bare lock cannot answer identity or date questions; two parties who want to compare must exchange indexes, or proofs once they exist.
- Risk: an implementation could get a detail of the construction wrong, such as hashing hex text instead of raw digests or omitting a prefix byte, and still be self-consistent.
  The RFC 6962 vectors and the blind verifier catch such an error, because they do not share our code.

### Confirmation

- The vector file includes RFC 6962 test vectors, and a property test recomputes both roots from the index alone.
  In `docs/spec/lock-v1-vectors.json` the tree vectors are `mth-ct-1` to `mth-ct-8`, beside `root-data-0` for the empty set, `root-data-5-rows-shuffled`, `root-data-byte-order-not-case-folded`, `root-license-entries-one-license-changed`, `record-set-digest-entries`, and the `index-check` vectors, among them `index-check-data-root-mismatch-rejected`.
- `tests/unit/core/test_merkle.py` checks the tree against a second implementation and the empty tree against the hash of no bytes.
  `tests/property/test_core_roots.py` checks that row order never matters, that a changed record hash changes only the data root, and that a changed license changes only the license root.
- `tests/property/test_oracle_index.py` checks that the index checks of `src/provsnap/_core/` agree with the blind verifier under `tests/oracle/` ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- A store test writes two record sets with equal records and different schemas, and reads both back.
  The store does not exist yet, and the test lands with it.

## Pros and Cons of the Options

### The RFC 6962 Tree over `[_id, _record_sha256]` in `_id` Order

Each leaf names a record and its hash, and the leaves are sorted by `_id` in byte order.

- Good, because it is a published construction with public test vectors, used by Certificate Transparency, Trillian, and Sigsum.
- Good, because domain separation and the power-of-two split avoid the second-preimage and duplicate-leaf flaws described above.
- Good, because key order allows proofs of absence as well as inclusion, provided the order is checked.
- Bad, because it costs about 17 times as much as a flat hash on the largest table, in pure Python.
- Neutral, because the consistency proofs of RFC 6962, which show that one log is a prefix of a later one, do not carry over: a record inserted in the middle of the `_id` order moves every later leaf.

### The Flat Hash, with Its Encoding Specified

Hash the concatenated sorted record hashes, with a fixed encoding.

- Good, because it is the simplest and fastest construction.
- Bad, because the membership proofs planned for 0.3 would then need lock version 2 and change every snapshot ID.
- Bad, because a subset of rows cannot be checked against it without every other leaf.

### The Same Tree over the Record Hashes in Sorted Order

Use RFC 6962 over the sorted list of `_record_sha256` values.

- Good, because it allows proofs of inclusion.
- Bad, because it does not allow proofs that a given `_id` is absent: leaves sorted by hash bracket a hash, not an identifier that a reader can name.

### Per-Row Inclusion Proofs in Bundles, in Place of the Index

Give each bundled row an audit path to the root instead of shipping the index.

- Good, because the tree makes them possible, and a recipient would not need the full index.
- Bad, because they are larger and need more code than the index for 0.1.
- Neutral, because the index does not rule them out later.

### A Sparse Merkle Tree Keyed by a Hash of Each `_id`

Place each record at a fixed position given by a hash of its key, so that absence is shown by an empty position.

- Good, because absence proofs need one path, not two.
- Bad, because there is no RFC-level standard with public vectors for it that we know of, and Trillian removed its experimental map implementation ([Trillian](https://raw.githubusercontent.com/google/trillian/master/CHANGELOG.md)).
- Bad, because a tree of depth 256 costs far more to build than a dense tree over 24.5 million leaves: each leaf lies on a path of 256 hashes, against about 25 in the dense tree.

## Open Questions and Further Research

- How sound is a proof of absence when the verifier does not hold the index?
  An absence proof is two inclusion proofs at adjacent indices whose `_id` values bracket the missing one; it shows absence only if the tree is sorted by `_id`, and a verifier who holds only the root cannot check that.
  A lock author who builds an unsorted tree could place a record outside its bracket.
  We would study this when proofs are designed for 0.3, starting from how RFC 9162 binds an inclusion proof to a leaf index and tree size ([RFC 9162](https://www.rfc-editor.org/rfc/rfc9162.txt)) (research priority: high).
- What proof format should 0.3 use?
  RFC 9162 defines inclusion proofs and their verification; a format for absence proofs over a key-sorted tree, and for proving several records at once, is ours to define.
  We would survey existing formats from the transparency-dev libraries and key-transparency designs before writing one (research priority: high).
- Can the 51-second cost on a full ChEMBL table be reduced without changing the construction?
  Hashing in a compiled extension, or in parallel over subtrees whose sizes are powers of two, gives the same root.
  We would benchmark both when the ChEMBL adapter is built (research priority: medium).
- The root of an empty record set is `SHA-256()` of no bytes, the same value as the digest of an empty file.
  The lock types every digest by its field, so we do not expect confusion; a reader comparing hashes by eye could still mistake one for the other, and the documentation should say so (research priority: low).
- Should the license columns move to a side table, so that a registry update does not copy a whole table?
  That choice is left to the store's design (research priority: medium).

## Related Decisions

- [ADR 0013](0013-exit-codes-and-error-model.md): exit code 4 for `index.lock_mismatch`.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the known-answer vectors and the blind verifier.
- [ADR 0017](0017-lock-in-three-parts.md): the `content` and `licensing` parts that hold the two roots.
- [ADR 0018](0018-canonical-json-and-number-domain.md): RFC 8785, which encodes each leaf.
- [ADR 0020](0020-record-hash-coverage.md): the record hash in each data leaf.
- [ADR 0021](0021-schema-hash.md): the schema hash in the record-set digest.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): a change of construction would be a new lock version.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store, where tables are kept under the record-set digest.
- [ADR 0038](0038-bundle-verification.md): bundles carry the full index of every record set they include.

## References

1. [RFC 6962: Certificate Transparency](https://www.rfc-editor.org/rfc/rfc6962.txt).
   B.
   Laurie, A.
   Langley, E.
   Kasper, Experimental, June 2013, obsoleted by RFC 9162.
   Accessed 2026-11-28.
2. [RFC 9162: Certificate Transparency Version 2.0](https://www.rfc-editor.org/rfc/rfc9162.txt).
   B.
   Laurie, E.
   Messeri, R.
   Stradling, Experimental, December 2021.
   Accessed 2026-11-28.
3. [transparency-dev/merkle test constants](https://raw.githubusercontent.com/transparency-dev/merkle/main/testonly/constants.go).
   transparency-dev, main branch.
   Accessed 2026-11-28.
4. [Trillian README](https://raw.githubusercontent.com/google/trillian/master/README.md) and [its changelog](https://raw.githubusercontent.com/google/trillian/master/CHANGELOG.md).
   Google.
   Accessed 2026-11-28.
5. [Sigsum Log Server Protocol](https://git.glasklar.is/sigsum/project/documentation/-/raw/main/log.md).
   Sigsum project, stable version 1.
   Accessed 2026-11-28.
6. [Bitcoin Core `src/consensus/merkle.cpp`](https://raw.githubusercontent.com/bitcoin/bitcoin/master/src/consensus/merkle.cpp).
   Bitcoin Core, master branch.
   Accessed 2026-11-28.
7. [CVE-2012-2459](https://services.nvd.nist.gov/rest/json/cves/2.0?cveId=CVE-2012-2459).
   National Vulnerability Database, NIST, published 2012-08-06.
   Accessed 2026-11-28.
8. [Attacking Merkle Trees With a Second Preimage Attack](https://flawed.net.nz/2018/02/21/attacking-merkle-trees-with-a-second-preimage-attack/).
   flawed.net.nz, 2018-02-21.
   Accessed 2026-11-28.
9. [OpenZeppelin `MerkleProof.sol`](https://raw.githubusercontent.com/OpenZeppelin/openzeppelin-contracts/master/contracts/utils/cryptography/MerkleProof.sol).
   OpenZeppelin Contracts, version 5.6.0.
   Accessed 2026-11-28.
10. [OpenZeppelin merkle-tree README](https://raw.githubusercontent.com/OpenZeppelin/merkle-tree/master/README.md).
    OpenZeppelin, master branch.
    Accessed 2026-11-28.
11. [Revocation Transparency](https://www.links.org/files/RevocationTransparency.pdf).
    B.
    Laurie and E.
    Kasper, 2012.
    Accessed 2026-11-28.
12. [Pro Git, 10.2 Git Internals: Git Objects](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects).
    Scott Chacon and Ben Straub, second edition.
    Accessed 2026-11-28.
13. [Content Identifiers (CIDs)](https://docs.ipfs.tech/concepts/content-addressing/).
    IPFS documentation.
    Accessed 2026-11-28.
14. [Prolly Trees](https://docs.dolthub.com/architecture/storage-engine/prolly-tree).
    Dolt documentation, DoltHub.
    Accessed 2026-11-28.
15. [What's up with all these Hashes?](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/).
    Tim Sehn, DoltHub, 2024-11-11.
    Accessed 2026-11-28.
16. [Internal Directories and Files](https://doc.dvc.org/user-guide/project-structure/internal-files).
    DVC User Guide, Iterative.
    Accessed 2026-11-28.
