# ADR 0037: Store and Catalog Consistency

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

A file enters provsnap's store in four steps: write it under `tmp/`, `fsync` it, rename it into place, and `fsync` its directory, so that after a crash a hash's name holds a complete file or nothing.
The SQLite catalog is an index that can be rebuilt from the files.
Runs share a lock that `gc` takes exclusively, and `gc` also skips anything newer than a grace period.
Journals live per run, and a preflight checks free space before a download.
We chose these rules because the store's first design was atomic without being durable, left the catalog's role and concurrent `gc` undefined, and could have trusted a truncated file after a crash.
Several rules copy what git, SQLite, and package managers already do.

## Context and Problem Statement

The store is a directory on local disk, `$PROVSNAP_HOME`, which defaults to the platform's user data directory.
It keeps each raw file once, read-only, under `blobs/sha256/` and its hash; record-set tables as Parquet under `tables/`; locks and reports under `snapshots/`; partial downloads in `tmp/`; and an SQLite index, `catalog.sqlite`.
Our first design wrote a download to `tmp/`, hashed it as it arrived, and renamed it into place when complete.
A review of that design found these gaps:

- A rename is atomic without being durable.
  A crash without `fsync` on the file and its directory can leave a short or empty file under a complete hash's name, and the next run would trust it.
  That gap follows from standard POSIX behavior, and we did not crash-test it.
- Nothing said which wins when a crash falls between a blob's rename and its catalog row.
- SQLite work runs in worker threads ([ADR 0009](0009-anyio-for-concurrency.md)), and a default `sqlite3` connection refuses to be used from a second thread.
  In a prototype, a default connection failed when used from a worker thread, and eight concurrent calls ran on eight different threads.
- `gc` removes blobs that no snapshot references, and a run in progress holds blobs that nothing references yet, because the lockfile is written last.
- The run journal lived in the snapshot directory.
  A failed run has no snapshot ID, and a failed run is where the journal matters most.
- Nothing checked free space.
  The ChEMBL 37 archive is 5,764,252,857 bytes compressed, its one database member is 30,480,314,368 bytes, and a ChEMBL lock needs about 36 gigabytes free at its peak.
- Python's `hashlib` offers no way to save the running state of an SHA-256 hash, so a resumed download cannot continue an interrupted hash.

The public record supports the points on durability, threads, and resumed hashing.
LWN's [Ensuring data reaches disk](https://lwn.net/Articles/457667/) (2011) says a newly created file "may require" a call to `fsync()` "of not just the file itself, but also of the directory in which it was created".
The article gives the sequence: create a temp file on the same filesystem, write it, "`fsync()` the temp file", rename it, and "`fsync()` the containing directory".
Dan Luu's [Files are hard](https://danluu.com/file-consistency/) says: "rename isn't atomic on crash.
POSIX says that rename is atomic, but this only applies to normal operation, not to crashes".
The 2009 [ext4 data-loss episode](https://lwn.net/Articles/322823/) shows the failure: after a crash "pretty much any file written to by any application (during the previous boot) was 0 bytes".
LWN concluded that "The real solution to this problem is to fix the applications".
The study by [Pillai et al.](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai) at OSDI 2014, the USENIX Symposium on Operating Systems Design and Implementation, found that persistence properties "vary widely among six popular Linux file systems".
It reported 60 vulnerabilities in eleven widely used applications, including databases and version control systems.
Apple's [`fsync(2)` page](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html) for macOS says the drive "may not physically write the data to the platters" for a long time, and that applications needing "tighter guarantees" should use "the `F_FULLFSYNC` `fcntl`".
For the thread rule, Python's [`sqlite3` documentation](https://docs.python.org/3/library/sqlite3.html) says that with the default `check_same_thread`, "`ProgrammingError` will be raised if the database connection is used by a thread other than the one that created it".
For the resume rule, Python's [`hashlib`](https://docs.python.org/3/library/hashlib.html) offers `copy()` to clone a hash object in memory and documents no way to save its state to disk.
Our prototype found that pickling a hash object fails.

## Decision Drivers

- After a crash, a hash's name in the store holds the complete file with that hash, or nothing.
- No run trusts a file because a catalog row says it exists.
- The catalog can be lost without losing data.
- `gc` never deletes a file that a running process still needs.
- A failed run leaves a journal that explains it.
- A run that would fill the disk stops before it starts, with a clear error.
- The rules work on Linux and macOS local filesystems.
- Identity never depends on file bytes that a library version may change.

## Prior Art and Market

Git "is a content-addressable filesystem", where "you can insert any kind of content into a Git repository, for which Git will hand you back a unique key" ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)).
Its [`git gc`](https://git-scm.com/docs/git-gc) prunes unreachable loose objects only when they are older than `gc.pruneExpire`, two weeks by default.
The page explains why: "when `git gc` runs concurrently with another process, there is a risk of it deleting an object that the other process is using but hasn't created a reference to".
Git calls its grace period and timestamp refresh a partial answer: "these features fall short of a complete solution, so users who run commands concurrently have to live with some risk of corruption".
That admission is the gap a lock closes.

In the [Nix store](https://nix.dev/manual/nix/stable/store/), "Store objects are immutable", and finished outputs are made read-only, mode 0444 or 0555.
Store paths are either content-addressed or input-addressed.
Collection starts from roots: `nix-store --gc` deletes "all paths in the Nix store not reachable via file system references from a set of 'roots'", where roots are symlinks under `gcroots`, and Nix also finds runtime roots of running processes "by scanning `/proc`".

Bazel's [remote cache](https://bazel.build/remote/caching) splits "The action cache, which is a map of action hashes to action result metadata" from "A content-addressable store (CAS) of output files".
That split resembles the one between our catalog and blobs, though Bazel's action cache is not rebuilt from the files.
Its local disk cache gained garbage collection by size and age in Bazel 7.4, through flags still marked experimental.

IPFS identifies content by a CID derived from "the content's cryptographic hash" ([IPFS documentation](https://docs.ipfs.tech/concepts/content-addressing/)).
Its [persistence page](https://docs.ipfs.tech/concepts/persistence/) treats the local block store as a cache: "IPFS uses garbage collection to free disk space on your IPFS node by deleting data that it thinks is no longer needed", unless the data is pinned.
"While IPFS guarantees that any content on the network is discoverable, it doesn't guarantee that any content is persistently available."

DVC, or Data Version Control, keeps a content-addressed cache keyed by file hashes, "usually MD5" ([internal files](https://doc.dvc.org/user-guide/project-structure/internal-files)), and links workspace files to it, making hard links and symlinks read-only "to protect against" in-place edits ([large dataset optimization](https://doc.dvc.org/user-guide/data-management/large-dataset-optimization)).
[`dvc gc`](https://doc.dvc.org/command-reference/gc) "doesn't do anything unless one or a combination of scope options are provided", and it warns that in a cache shared among projects, "using `dvc gc` in one project will break those overlapping data links in the other projects".

The [cache documentation](https://docs.astral.sh/uv/concepts/cache/) of `uv` says the cache "supports multiple concurrent readers and writers" and that "`uv` blocks cache-modifying operations while other `uv` commands are running".
It also says each cache bucket is versioned so that several `uv` versions "can safely read and write to the same cache directory".
The same page warns that "it's never safe to modify the cache directly".

SQLite describes itself as built for "local data storage for individual applications and devices" ([appropriate uses](https://www.sqlite.org/whentouse.html)), and it is often used "as a cache of relevant content" held elsewhere, which is what a rebuildable catalog is.
A catalog in [WAL mode](https://www.sqlite.org/wal.html), SQLite's write-ahead log, has limits: "readers do not block writers and a writer does not block readers", while "there can only be one writer at a time".
The same page says "WAL does not work over a network filesystem".
SQLite's [corruption guide](https://www.sqlite.org/howtocorrupt.html) warns about bugs in file locking, which it says is "especially true of network filesystems and NFS in particular" (NFS is the Network File System).
For the catalog's schema version, [`PRAGMA user_version`](https://www.sqlite.org/pragma.html#pragma_user_version) is "an integer that is available to applications to use however they want".

| System | Address | Catalog or index | Durable write | Collection | Concurrency with collection |
| --- | --- | --- | --- | --- | --- |
| git | SHA-1 of a header and the content | Refs and packs; objects are the truth | Written by git internally | `git gc`, unreachable objects older than two weeks | Grace period and timestamp refresh; "some risk of corruption" |
| Nix | Content or input hash | Store objects and their references | Builds into the store under locks | `nix-store --gc` from roots | Runtime roots found by scanning processes |
| Bazel disk cache | Hash of the output | Action cache | Not documented here | By size or age (experimental) | Collects while idle |
| IPFS | CID of the root block | Pins and MFS, the mutable filesystem of IPFS | Not documented here | Unpinned blocks | Pins added on import |
| DVC | MD5 of content | `.dvc` files in git | Not documented here | `dvc gc` with explicit scopes | Breaks other projects sharing a cache |
| `uv` | Versioned buckets | The cache layout itself | Not documented here | `uv cache prune` | Blocks while other `uv` commands run |
| provsnap | SHA-256 of the raw bytes | Rebuildable SQLite index | Write, `fsync`, rename, `fsync` the directory | `provsnap gc`, only when asked | Shared `flock` for runs, exclusive for `gc`, plus a grace period |

Researchers on clusters care, because `$PROVSNAP_HOME` often sits on a shared home directory there, and a store that corrupts quietly would invalidate every lock built on it.
Companies that run provsnap in continuous integration care that a killed job leaves a store that the next job can trust.

## Considered Options

1. Settle the store's write, catalog, locking, journal, disk, and resume rules now, before any store code exists (chosen).
2. The rules of our first design, with fixes as problems appear.
3. An existing content-addressed store.

## Decision Outcome

We chose option 1.
The four-step write is the sequence LWN describes and the one meant to make a hash's name trustworthy after a crash.
Treating the catalog as an index that is never trusted over the files removes the question of which wins after a crash.
The store lock, shared for runs and exclusive for `gc`, closes, on a local filesystem, the race that the Git documentation admits its grace period leaves open, and the grace period remains as a second line.
The other rules close the remaining gaps: a per-run journal, a free-space check, and a second hashing pass.

### Rules

- A file enters the store in four steps: write it under `tmp/`, `fsync` it, rename it into place, and `fsync` its directory.
- The catalog is an index that can be rebuilt from `blobs/`, `tables/`, and `snapshots/`.
  Files are written before their catalog rows, and a row whose file is missing or has the wrong size is never trusted.
- The catalog keeps its schema version in `PRAGMA user_version`, and schema changes migrate by that version.
- The catalog runs in WAL mode, through one connection per process behind a capacity limiter of one.
- Every run holds a shared `flock` on the store, and `gc` takes it exclusively.
  Like `git gc`, `gc` also skips anything newer than a grace period.
- Nothing is deleted implicitly: `provsnap gc` removes blobs that no snapshot references, and only when asked.
- Each run writes its journal to `runs/<run_id>/run.jsonl`, and a successful run links that journal from its snapshot directory.
- Before a download, a preflight compares free space with the `Content-Length` plus the adapter's declared unpacked size.
  Running out of space, `ENOSPC`, is a store error, exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- A resumed download hashes its partial file again, and `content_sha256` is computed in a second pass over the finished blob.
- Record-set tables sit behind the `TableStore` port ([ADR 0008](0008-pure-core-behind-six-ports.md)), keyed as [ADR 0023](0023-record-set-root-merkle-tree.md) sets out.
- Parquet rows sort by `_id`, with `zstd` compression.
  Tables sort in memory up to a stated size, and above it the writer writes sorted runs.
  Identity comes from the root hash, never from the Parquet bytes.

### Consequences

- Good: after a crash, a hash's name in the store is meant to hold a complete, durable file or nothing; no crash test has confirmed it yet.
- Good: the catalog can be deleted and rebuilt.
  That rebuild limits the damage if WAL mode misbehaves on NFS, where `$PROVSNAP_HOME` often sits on clusters; we have not tested that case.
- Good: a failed run's journal survives in `runs/`, where it can be read without a snapshot ID.
- Good: several rules copy what SQLite, git, and package managers already do.
- Bad: resuming a large download costs a full read of its partial file.
- Bad: every store write costs two `fsync` calls, which is slow on some filesystems for many small files.
- Bad: a durable `fsync` on macOS is expected to need `F_FULLFSYNC`, and we have not verified that.
  Apple's man page and SQLite's [`fullfsync` pragma](https://www.sqlite.org/pragma.html#pragma_fullfsync), which is off by default, both point that way.
- Risk: Linux has emulated `flock` on NFS with byte-range locks since 2.6.12, and with the `local_lock` mount option other clients do not see the lock at all ([`flock(2)`](https://man7.org/linux/man-pages/man2/flock.2.html)), so the store lock may not exclude `gc` on another machine.
  The grace period still protects recent files, and a rebuild of the catalog repairs the index.
- Risk: we have not decided whether a reused blob is also hashed again on every read, beyond the size check.
  A blob corrupted on disk after its write would pass the size check until `verify` hashes it.
- Risk: Parquet output bytes change between writer versions, since each file records its writer in `created_by` ([Parquet format](https://raw.githubusercontent.com/apache/parquet-format/master/src/main/thrift/parquet.thrift)) and our prototype found different bytes on two pyarrow versions.
  That variation is why identity comes from the root hash.

### Confirmation

A test kills a run with `SIGKILL` at seeded random points and resumes it.
A killed process leaves the operating system's page cache in place ([Ensuring data reaches disk](https://lwn.net/Articles/457667/)), so this test does not show durability against power loss; no test of that exists yet.
Others truncate a blob after its rename and expect detection on reuse, hold a run open during `gc` and expect its blobs to survive, and rebuild a deleted catalog and expect an equal one.
These tests arrive with the store code; none exists yet.

## Pros and Cons of the Options

### Settle the Rules Now

We write down durability, the catalog's role, locking, journals, disk checks, and resume before writing the store.

- Good, because the crash and concurrency tests can be written first, against fixed rules.
- Good, because several rules have a precedent we can read, from LWN, git, SQLite, Nix, and `uv`.
- Bad, because some rules, such as `F_FULLFSYNC` on macOS and WAL on NFS, rest on documentation rather than our own tests.
- Neutral, because the rules add little code; most of them fix the order of steps the store's design already takes.

### The Rules of Our First Design, with Fixes as Problems Appear

We would write, hash, and rename, and fix what breaks.

- Good, because the first version would be smaller.
- Bad, because the failures in question, a zero-length file under a valid name or a blob deleted under a running job, are silent, and would be found only by users who lost data.
- Bad, because a store format already in use is harder to change than one not yet written.

### An Existing Content-Addressed Store

We would build on git-annex, DVC's cache, an IPFS node, or a Bazel-style CAS.

- Good, because those stores have years of use behind them.
- Bad, because each brings its own address scheme, metadata, or daemon: DVC hashes with MD5 by default, IPFS addresses depend on chunking and layout ([IPFS documentation](https://docs.ipfs.tech/concepts/content-addressing/)), and git-annex needs a git repository.
- Bad, because our store is small: blobs by SHA-256, Parquet tables by root, and an index.
  We write our own store, and it is too small to justify a dependency.

## Open Questions and Further Research

- Does the store survive power loss and process kills on the filesystems our users have: ext4, XFS, Btrfs, APFS (the Apple File System), and NFS home directories?
  The rules rest on documented behavior, and Pillai et al. show that such behavior differs between file systems.
  A crash-injection test on each, including `F_FULLFSYNC` on APFS, would turn documentation into evidence.
  (research priority: high)
- How does the store behave when `$PROVSNAP_HOME` is on NFS?
  SQLite says WAL "does not work over a network filesystem", and `flock` semantics change there, which matters because clusters often put home directories on NFS.
  We would test a rebuildable catalog and the store lock on a real cluster, and decide whether to detect a network file system and refuse WAL there.

    (research priority: high)

- Should a reused blob be hashed again on every read, or only checked for size?
  Hashing costs a full read of blobs up to about 6 gigabytes; skipping it lets bit rot pass until `verify`.
  Measuring read throughput against typical run sizes would inform the choice.
  (research priority: medium)
- What is the "stated size" above which the writer writes sorted runs, and how much memory does a sort of a full ChEMBL activity table need?
  Our prototype measured the per-record state held in memory as fixed-width digests, 0.78 gigabytes packed for 24.5 million rows; the threshold itself is not yet set.
  (research priority: medium)
- How long should the `gc` grace period be?
  git uses two weeks.
  Our runs hold the store lock, so the period only has to cover processes that do not, such as a crashed run's leftovers.
  (research priority: low)
- Should the catalog run with `synchronous=FULL`, or is `synchronous=NORMAL` enough for an index that can be rebuilt?
  SQLite says WAL with `NORMAL` "is always consistent" and "does lose durability" ([PRAGMA documentation](https://www.sqlite.org/pragma.html#pragma_synchronous)).
  A lost catalog row only costs a rebuild.
  (research priority: low)
- Should the store layout carry a version of its own, as the cache buckets of `uv` do, so that two provsnap versions can share one `$PROVSNAP_HOME`?
  `PRAGMA user_version` versions the catalog, not the directory layout.
  (research priority: low)

## Related Decisions

- [ADR 0008](0008-pure-core-behind-six-ports.md): the ports, including `BlobStore`, `Catalog`, and `TableStore`.
- [ADR 0009](0009-anyio-for-concurrency.md): the worker threads through which SQLite and file writes run.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes, including 7 for a store error.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set root and the table key.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem bulk path, whose downloads use the disk preflight and resume rules.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL archive, whose size the preflight checks.
- [ADR 0038](0038-bundle-verification.md): bundles, which stage in `tmp/` before admission to the store.

## References

1. [Ensuring Data Reaches Disk](https://lwn.net/Articles/457667/).
   Jeff Moyer, LWN.net, September 7, 2011.
   Accessed 2026-11-28.
2. [Files Are Hard](https://danluu.com/file-consistency/).
   Dan Luu, undated (appendix updated with 2017 results).
   Accessed 2026-11-28.
3. [ext4 and Data Loss](https://lwn.net/Articles/322823/).
   Jonathan Corbet, LWN.net, March 11, 2009.
   Accessed 2026-11-28.
4. [All File Systems Are Not Created Equal: On the Complexity of Crafting Crash-Consistent Applications](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai).
   Thanumalayan Sankaranarayana Pillai et al., OSDI 2014, USENIX, October 2014.
   Accessed 2026-11-28.
5. [fsync(2)](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html).
   Apple, Mac OS X man pages archive.
   Accessed 2026-11-28.
6. [sqlite3: DB-API 2.0 Interface for SQLite Databases](https://docs.python.org/3/library/sqlite3.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
7. [hashlib: Secure Hashes and Message Digests](https://docs.python.org/3/library/hashlib.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
8. [Git Internals: Git Objects](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects).
   Scott Chacon and Ben Straub, Pro Git, 2nd edition.
   Accessed 2026-11-28.
9. [git-gc](https://git-scm.com/docs/git-gc).
   The Git project, last updated in 2.52.0.
   Accessed 2026-11-28.
10. [Nix Store](https://nix.dev/manual/nix/stable/store/).
    NixOS project, Nix 2.34.9 Reference Manual.
    Accessed 2026-11-28.
11. [Remote Caching](https://bazel.build/remote/caching).
    Bazel, modified 2026-11-05.
    Accessed 2026-11-28.
12. [Content Identifiers (CIDs)](https://docs.ipfs.tech/concepts/content-addressing/).
    IPFS documentation, undated.
    Accessed 2026-11-28.
13. [Persistence, Permanence, and Pinning](https://docs.ipfs.tech/concepts/persistence/).
    IPFS documentation, undated.
    Accessed 2026-11-28.
14. [Internal Directories and Files](https://doc.dvc.org/user-guide/project-structure/internal-files).
    DVC documentation, Iterative, undated.
    Accessed 2026-11-28.
15. [Large Dataset Optimization](https://doc.dvc.org/user-guide/data-management/large-dataset-optimization).
    DVC documentation, Iterative, undated.
    Accessed 2026-11-28.
16. [dvc gc](https://doc.dvc.org/command-reference/gc).
    DVC documentation, Iterative, undated.
    Accessed 2026-11-28.
17. [Caching](https://docs.astral.sh/uv/concepts/cache/).
    uv documentation, Astral, October 14, 2026.
    Accessed 2026-11-28.
18. [Appropriate Uses for SQLite](https://www.sqlite.org/whentouse.html).
    SQLite, updated 2025-05-31.
    Accessed 2026-11-28.
19. [Write-Ahead Logging](https://www.sqlite.org/wal.html).
    SQLite, updated 2026-08-25.
    Accessed 2026-11-28.
20. [How to Corrupt an SQLite Database File](https://www.sqlite.org/howtocorrupt.html).
    SQLite, updated 2026-04-13.
    Accessed 2026-11-28.
21. [Pragma Statements Supported by SQLite](https://www.sqlite.org/pragma.html#pragma_user_version).
    SQLite, updated 2026-11-18.
    Accessed 2026-11-28.
22. [flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html).
    Linux man-pages 6.19, February 8, 2026.
    Accessed 2026-11-28.
23. [parquet.thrift](https://raw.githubusercontent.com/apache/parquet-format/master/src/main/thrift/parquet.thrift).
    Apache Parquet format, master branch.
    Accessed 2026-11-28.
