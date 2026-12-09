# ADR 0072: Every Read of a Blob Is Hashed, and a Promotion Heals a Blob That Fails Its Hash

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

Provsnap hashes a blob every time it reads one from its store, and a blob whose bytes do not hash to its name fails the read with an integrity error, exit 4, that names the blob.
When a later download of the same file is promoted into the store, the promotion hashes the file it finds under the digest's name.
If that file fails, the promotion renames the verified download over it, so an ordinary run repairs a damaged blob.
We chose this because a check of presence and size alone lets a blob changed without changing its size be pinned into a new lock, while deleting a blob that fails would delete data that nobody asked to delete.
Parts of this record are proposed and not yet approved, and we approve or change them with the store milestone's batch of records.
They are the read's own checks of the file, what a lookup treats as absent, the second pass over a finished download, which blob a lookup by content returns, and two promotions of one digest.
They also cover the revalidation rows that a failed read drops, what a promotion refuses under a digest's name, and the blob row that a promotion corrects.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) keeps each raw file once, read-only, under `blobs/sha256/` and its SHA-256, the file's `raw_sha256`, and indexes it in an SQLite catalog that is never trusted over the files.
A run that needs a file already in the store reuses the blob instead of downloading it again.
ADR 0037 checks a reused blob's presence and size, and leaves open whether it is also hashed on every read: "A blob corrupted on disk after its write would pass the size check until `verify` hashes it."

The threat model that we approved for provsnap names the case that this leaves open.
Another local user, a restored backup, or bit rot changes bytes in a blob without changing its size; `lock` then reuses the blob, pins the altered data under a new snapshot ID that is consistent with itself, and `bundle` ships it.
A size check cannot see such a change, and the snapshot ID cannot either.
That ID is the hash of the lock's `content` ([ADR 0017](0017-lock-in-three-parts.md)), which provsnap computes from the upstream state that the run observed ([ADR 0029](0029-determinism-scope.md)), and a reused blob is what the run observes.
The threat model answers with a control that we approved: blobs are hashed on every read, whether for normalization, bundling, or unpacking, and a mismatch with the blob's name is an integrity error that names the blob.
The same control verifies a table read from the store against its record-set digest before `bundle` or `export` writes it, which arrives with the tables ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).

A hashing read detects a damaged blob but does not repair it.
In the store's first design, a promotion that found a file of the right size under a digest's name dropped its own download and kept that file.
A damaged blob would then fail every later read, and a run that fetched the file again, with bytes that had passed every check, would throw them away and keep the damaged ones.
Revalidation ([ADR 0077](0077-revalidating-stored-files.md)) opens a second path to the same dead end: a later run asks the host whether the file changed, is told that it has not, and uses the stored blob, so it downloads nothing and promotes nothing.

A read can also meet things that are not a blob.
The catalog may hold a row whose file is shorter than the row says, as after a crash that the four-step write of ADR 0037 was meant to prevent.
Two runs may promote one file at the same moment, and the name of a blob may hold a link or a directory that someone else put there ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)).

So the question this record answers is how the store keeps a blob changed in place out of every lock, and how a damaged blob is repaired.

## Decision Drivers

- A blob changed without changing its size never enters a lock unnoticed.
- A failure names the blob, so that a user can find it and judge what happened.
- A damaged blob is repaired by an ordinary run that fetches the file again, without a command of its own.
- Nothing in the store is deleted implicitly ([ADR 0037](0037-store-and-catalog-consistency.md)).
- The check reads no more than the read that happens anyway, wherever it can.
- The store's answers never depend on timing, even when two runs promote one file at once.
- The store never follows or replaces a link under a digest's name.

## Prior Art and Market

Content-addressed stores differ in when they check a stored object against its address, and in what they do with one that fails.

- **IPFS:** in Kubo, `Datastore.HashOnRead` is "A boolean value", "If set to true, all block reads from the disk will be hashed and verified", its default is `false`, and the documentation warns that it "will cause increased CPU utilization" ([Kubo configuration](https://raw.githubusercontent.com/ipfs/kubo/master/docs/config.md)).
- **npm:** "All data that passes through the cache is fully verified for integrity on both insertion and extraction" ([npm-cache](https://docs.npmjs.com/cli/v11/commands/npm-cache)).
  Cache corruption "will either trigger an error, or signal to `pacote`" that the data must be fetched again, which `pacote` does automatically, and `npm cache verify` checks the whole cache when asked.
- **`pnpm`:** with `verifyStoreIntegrity`, which is on by default, "if a file in the store has been modified, the content of this file is checked before linking it to a project's `node_modules`" ([`pnpm` store settings](https://pnpm.io/settings/store)).
  The same page warns that the setting "does not make a store that is writable by untrusted users safe", because such a user can alter both the contents and the metadata that verifies them.
- **Nix:** `nix-store --verify --check-contents` checks "that the contents of every valid store path has not been altered", by an SHA-256 hash compared with the hash in its database ([`nix-store --verify`](https://nix.dev/manual/nix/stable/command-ref/nix-store/verify)).
  The page warns that the check is slow for large stores, and with `--repair` the command tries to repair a modified path by downloading it again.
- **Git:** `git fsck` "Verifies the connectivity and validity of the objects in the database", as a command that the user runs ([`git fsck`](https://git-scm.com/docs/git-fsck)).

| Tool | When a stored object is hashed | What happens to one that fails |
| --- | --- | --- |
| IPFS (Kubo) | On every block read, only with `HashOnRead`, off by default | Not stated on the configuration page |
| npm cache | On insertion and on extraction, and in `npm cache verify` | An error, or a fresh download |
| `pnpm` | Before linking a file that has been modified | Not stated on the settings page |
| Nix | In `nix-store --verify --check-contents` | Printed; with `--repair`, downloaded again |
| Git | In `git fsck` | Reported by the command |
| Provsnap | On every read, and when a promotion finds the file | An integrity error that names the blob; healed by the next promotion of a fresh download |

Provsnap sits with npm, which checks on every extraction, rather than with the tools that check on demand, because a lock built on a damaged blob is the product that a user hands on.
The people who care are researchers whose stores live on shared cluster filesystems or are restored from backups, and companies that carry a store between continuous-integration jobs.
Anyone who later rebuilds a dataset from a lock and expects its bytes cares too.

## Considered Options

1. Hash every read, and heal a failed blob when a promotion of a fresh download finds it (chosen).
2. Check presence and size on reuse, and hash only in `verify`.
3. Hash every read, and keep any file that a promotion finds under the digest's name.
4. Hash a stored file only when its modification time has changed since the store wrote it.
5. Delete or move aside a blob as soon as a read fails its hash.

## Decision Outcome

We chose option 1.
Hashing every read closes the gap that ADR 0037 left: a same-size change fails at the first read that would use it, with an error that names the blob.
The hash runs beside the read that normalizing, bundling, or unpacking makes anyway, so a reused blob costs no read of its own; only a promotion that finds a file already in place reads it in addition.
The heal repairs a damaged blob in an ordinary run, and it can place only bytes that hash to the name, because the download it renames has passed its own checks.
Nothing is deleted without being asked: the failed blob stays in place until a verified file replaces it, or until the user removes it.
Dropping the failed blob's revalidation rows sends the next run to the host for the whole file, which is what lets the heal happen.

### Rules

#### Rules We Have Decided

- Every read of a blob from the store hashes its bytes, whether the read is to normalize the file, to bundle it, or to unpack it.
- A read whose digest differs from the blob's name fails with the integrity error `store.blob_mismatch`, exit 4 ([ADR 0013](0013-exit-codes-and-error-model.md)), whose message names the blob by its digest.
- A read that fails leaves the blob in place, because nothing is deleted implicitly ([ADR 0037](0037-store-and-catalog-consistency.md)).
- When a promotion finds a file under the digest that it is about to fill, it reads that file through the same hashing read.
  If the file does not hash to its name, the promotion renames the verified download over it.
- A resumed download hashes its partial file again, and `content_sha256` is computed in a second pass over the finished file ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A table read from the store is verified against its record-set digest before `bundle` or `export` writes it, when the tables arrive ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).
- A data error raised on the bytes of a blob already in the store carries the store as its origin, exit 4, the origin of bytes that a lock pins ([ADR 0013](0013-exit-codes-and-error-model.md), [ADR 0070](0070-one-order-for-every-error-family.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- A read opens the blob without following a link ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), checks that it is a regular file, and, where the catalog has a row for it, that its size is the row's.
- A blob whose file size differs from its row's is treated as absent by a lookup.
  The next promotion of that digest renames its file into place when the file under the name is wrong.
  When that file has the verified size and hashes to its name, the promotion keeps it and corrects only the row.
- **The second pass.**
  After a download returns a whole file, the store reads the partial file once more before the rename, computing `raw_sha256` again and `content_sha256` with the decoder of `provsnap._core.artifacts`.
  A raw digest that differs from the download's is `store.blob_mismatch`.
  A gzip file that the decoder rejects there is `artifact.gzip_invalid` with its origin upstream, exit 6, because those bytes were fetched in this run ([ADR 0013](0013-exit-codes-and-error-model.md)).
  Either way the partial file is removed and nothing is promoted.
- Two runs that promote one digest at once both reach the catalog's insert of the blob's row, which does nothing when an equal row exists ([ADR 0074](0074-catalog-checked-open-and-connection.md)), so the store keeps one blob and one row.
- A promotion writes into the catalog the facts of the blob that it has just verified, whether it renamed its download into place or kept a whole file that it found under the name.
  A row of that digest whose size or `content_sha256` differs from those facts is replaced by them in the same transaction, the blob's encodings and revalidation rows staying, and an equal row is kept.
  The catalog is never trusted over the files ([ADR 0037](0037-store-and-catalog-consistency.md)), and a row left to disagree with a whole file would make the blob read as absent, and its file be downloaded again, on every run until a rebuild.
- Several blobs may share one `content_sha256`, as when the same content is compressed twice into different bytes.
  A lookup by `content_sha256` returns, among the blobs whose files pass the presence and size check, the one whose `raw_sha256` sorts first, so that the answer never depends on timing.
- When a read fails its hash, the store deletes that blob's revalidation rows ([ADR 0077](0077-revalidating-stored-files.md)) before it raises, so that the next run downloads the file whole and its promotion heals the blob.
  A failure of that deletion, such as a catalog that stays busy past its bound, never replaces the integrity error, which ranks before every store error ([ADR 0070](0070-one-order-for-every-error-family.md)).
  The store raises the integrity error with the deletion's error as its cause, and the next failed read tries the deletion again.
  The read that the heal makes of a failing file deletes those rows in the same way, before the promotion writes the download's new row, and that order is intended.
- A promotion renames over a regular file only.
  A link, a directory, or anything else that is not a regular file under a digest's name is refused with `store.unusable`, exit 7, and left for the user to remove, whether a lookup, a read, or a promotion meets it.

### Consequences

- Good: a blob changed without changing its size fails at the first read that would use it, so it never reaches a lock, and the error names the blob.
- Good: a damaged blob is repaired by the next run that downloads its file, and only bytes that hash to the blob's name can replace it.
- Good: nothing is deleted on the store's own initiative; a failed blob stays for the user to inspect until a verified file replaces it.
- Good: a lookup by content gives the same answer on every run, and two runs that promote one file leave one blob.
- Bad: a promotion that finds the blob already present reads it in full, which for a large archive, such as the 5,764,252,857 bytes of ChEMBL 37 ([ADR 0037](0037-store-and-catalog-consistency.md)), is a second read of several gigabytes.
- Bad: a damaged blob whose file the host no longer serves in the same form cannot be healed, because a fresh download has another digest.
  Every lock that pins the old bytes then fails at the read until the user removes the blob.
- Neutral: a hashing read knows its digest only at its end, so a caller treats nothing it derived from the bytes as valid until the read has ended without an error.
- Neutral: the run after a failed read downloads the file whole instead of asking whether it changed, which costs one download for each damaged blob.
- Risk: a file changed after a read that passed is not seen until the next read.
  Every read hashes again, so the change is caught before any later use, but a lock already written from the earlier read stands.

### Confirmation

The store milestone's tests check these rules, those proposed for approval among them.
The contract suite `tests/contract/test_blob_store.py` holds the real store and the in-memory store of the tests to the same rules by error class and code, and the store's own tests pin each whole message.

- `tests/unit/store/test_blobs_reading.py` and `tests/unit/store/test_files_reading.py` check that a stored blob with one byte flipped and its size unchanged fails its read at its end with `store.blob_mismatch` naming that blob, with the exact error class and its whole message, and that the blob stays in place.
  They also check that a blob that is missing or resized fails before its first chunk, and that a link, a directory, or a FIFO under a digest's name is refused and never followed, its target unchanged.
- `tests/unit/store/test_blobs_reading.py` checks that a failed read deletes the blob's revalidation rows, and that a deletion that fails becomes the cause of the integrity error, never its replacement, and is tried again at the next failed read.
- `tests/fault/test_store_download.py` checks that after that flip, a run that is told the file has not changed fails its read, and the next run downloads the file whole and heals the blob.
  The run after it is told again that the file has not changed.
- `tests/unit/store/test_blobs_storing.py` checks that a promotion of a fresh download heals the flipped blob, after which the store checker in `tests/storecheck/`, written without reading the store's code, accepts the store, and that a promotion keeps a blob that passes its read.
  `tests/contract/test_blob_store.py` checks that a heal drops every revalidation row of the healed blob before it adds its own.
- `tests/unit/store/test_blobs_storing.py` checks that a blob truncated after its rename is treated as absent when it is next looked up, and the next promotion replaces it.
  `tests/unit/store/test_blobs_reading.py` checks that a file is trusted only at its row's size.
- `tests/unit/store/test_files_reading.py` checks that the second pass computes both digests from the bytes on the disk, a gzip file's `content_sha256` from what it decodes to.
  With `tests/unit/store/test_blobs_storing.py`, it checks that a partial file changed on disk after its download returned fails its second pass with `store.blob_mismatch`.
  Both check that a gzip file that the decoder rejects there is `artifact.gzip_invalid` from upstream, and neither file is promoted.
- `tests/unit/store/test_files_reading.py` checks that a gzip blob already in the store that hashes to its name but fails to decode is a data error whose origin is the store.
- `tests/fault/test_store_download.py` checks that a partial kept by a failed run is resumed by the next run and promoted as the whole file's blob, which a resume that did not hash its partial again would miss.
- `tests/contract/test_blob_store.py` checks that two promotions of one digest at once leave one whole blob, and `tests/unit/store/test_blobs_storing.py` that two stores of one body at once leave one blob and one row.
  `tests/fault/test_store_processes.py` checks that two runs in two processes that fetch the same files at once leave one blob for each file, with rows that agree with them.
- `tests/unit/store/test_blobs_storing.py` checks that a promotion replaces a row whose `content_sha256` disagrees with the file it has just verified.
  `tests/unit/store/test_catalog_rows.py` checks that a blob row whose size, or whose content digest alone, differs from the blob being added is replaced in one transaction, its encodings and revalidation row staying, and that an equal row is kept.
- `tests/contract/test_blob_store.py` and `tests/unit/store/test_catalog_rows.py` check that a lookup by `content_sha256` returns, of the present blobs of that content, the one whose `raw_sha256` sorts first.
- `tests/unit/store/test_blobs_storing.py` checks that a promotion never renames over a link under a digest's name and leaves the link's target unchanged, and `tests/unit/store/test_files_writing.py` that a link, a directory, or a FIFO under the name is refused with `store.unusable` and left in place.
- `tests/fault/test_store_processes.py` kills a child process at each step of a promotion, both ways of its heal included, and checks that a damaged blob is healed and a whole one kept.
- No test checks yet that a table read from the store is verified against its record-set digest, since the tables arrive with the engine milestone ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).
  Nor does any test check that normalizing, bundling, and unpacking read through the hashing read, since the code that does them arrives with later milestones.

The milestone's review package shows the tests failing with each control disabled.
They are a read that does not compare its digest at its end, a promotion that keeps a file without hashing it, and a failed read that keeps the blob's revalidation rows.

## Pros and Cons of the Options

### Hash Every Read, and Heal in a Promotion

Every read hashes its bytes, and a promotion that finds a file under its digest hashes it and replaces it if it fails.

- Good, because a same-size change is caught before it reaches a lock, and the error names the blob.
- Good, because an ordinary run repairs the blob, with bytes that hash to its name.
- Good, because nothing is deleted implicitly.
- Bad, because a promotion that finds its blob present reads it in full.
- Neutral, because the hash rides on reads that normalizing, bundling, and unpacking make anyway.

### Presence and Size on Reuse, and a Hash Only When Verifying

The first design's check: a reused blob is trusted if it exists and has its row's size.

- Good, because reuse costs no read.
- Bad, because a change that keeps the size passes, and a lock pins the altered bytes, which is the threat that the control answers.
- Bad, because the damage is found only when someone runs `verify`, after the lock has been shared.

### Hash Every Read, and Keep What a Promotion Finds

Reads hash, but a promotion that finds a file of the right size keeps it unchecked.

- Good, because a promotion reads nothing extra.
- Bad, because a damaged blob is never repaired: every later read fails, and a fresh download that passed its checks is thrown away.
- Bad, because a run that is told a file has not changed never promotes, so revalidation would make the failure permanent.

### Hash Only When the Modification Time Changed

The store remembers each blob's modification time and hashes a blob only when the time differs, which is cheaper on reuse.

- Good, because an unchanged blob costs no hash.
- Bad, because a writer who can change a blob can also set its time back, and a tool that restores files from a backup may restore their times, so the change would pass.
- Bad, because bit rot changes bytes without changing any time.

### Delete or Move Aside a Failed Blob at Once

The read that fails removes the blob, or moves it to a quarantine directory.

- Good, because the next run finds no blob and downloads the file.
- Bad, because the store would delete or move data that nobody asked it to, which [ADR 0037](0037-store-and-catalog-consistency.md) rules out.
- Bad, because the evidence of what changed would be gone or moved before the user could look at it.

## Open Questions and Further Research

- How much does hashing every read cost on the largest blobs, next to the work that reads them?
  A measurement of hashing throughput on the ChEMBL archive and the PubChem bulk files, beside the time their normalization takes, would show whether the read that happens anyway hides the hash or not (research priority: medium).
- Should provsnap offer a check of the whole store on demand, as `nix-store --verify --check-contents` and `npm cache verify` do?
  `verify` checks a lock's artifacts, not every blob, and a store-wide check would find damage before a run needs the blob (research priority: low).
- Should a blob that fails and cannot be healed, because its host no longer serves those bytes, be reported by a maintenance command?
  It stays in place, and only the user's removal or `gc` clears it (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0009](0009-anyio-for-concurrency.md): the hashing read runs in a worker thread that polls for cancellation.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 4 for an integrity failure, and the origins that decide a data error's exit code.
- [ADR 0017](0017-lock-in-three-parts.md): the snapshot ID, the hash of the lock's `content`.
- [ADR 0029](0029-determinism-scope.md): `content` as a function of the upstream state that a run observed.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store, its catalog, and the open question on hashing a reused blob that this record settles.
- [ADR 0070](0070-one-order-for-every-error-family.md): the order that puts an integrity error before a store error.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): no link followed below the store's root.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog's insert that does nothing when an equal row exists.
- [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md): the partial file that the second pass reads, and what a run keeps of it.
- [ADR 0077](0077-revalidating-stored-files.md): the revalidation rows that a failed read drops.
- [ADR 0081](0081-record-set-tables-land-in-m3a.md): the tables, whose read follows the same control.

## References

1. [Kubo configuration](https://raw.githubusercontent.com/ipfs/kubo/master/docs/config.md), section `Datastore.HashOnRead`.
   The IPFS Kubo project, master branch.
   Accessed 2026-12-03.
2. [npm-cache](https://docs.npmjs.com/cli/v11/commands/npm-cache).
   npm Docs, version 11.21.3.
   Accessed 2026-12-03.
3. [Settings: Store](https://pnpm.io/settings/store), section `verifyStoreIntegrity`.
   pnpm documentation.
   Accessed 2026-12-03.
4. [`nix-store --verify`](https://nix.dev/manual/nix/stable/command-ref/nix-store/verify).
   NixOS project, Nix 2.34.9 Reference Manual.
   Accessed 2026-12-03.
5. [git-fsck](https://git-scm.com/docs/git-fsck).
   The Git project, last updated in 2.53.0.
   Accessed 2026-12-03.
