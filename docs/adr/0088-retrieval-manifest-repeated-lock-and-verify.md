# ADR 0088: Each Run's Retrieval Manifest Is a JSON Lines File Beside Its Snapshot's Lock, a Repeated `lock` Keeps the First Lock, and `verify` Requires What `content` Names

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

Each run of `lock` writes a retrieval manifest, a JSON Lines file of one canonical JSON object for each blob the run read, named `retrieval-<run_id>.jsonl` and placed beside the snapshot's `snapshot.lock`, so that every run of one snapshot keeps its own.
A repeated `lock` of one snapshot keeps the first valid `snapshot.lock` in the store, adds the new run's manifest and journal beside it, and gives the user's output file the new run's lock.
`verify` reads the store without changing it, requires every pinned artifact and every record set's table that the lock's `content` names, checks the manifest that `context` names when it is present, and reports every item as `ok`, `absent`, or `mismatch`.
It exits 4 on any mismatch, 5 with `verify.absent` when nothing mismatches and something that `content` names is absent, and 0 otherwise, so the absence of the manifest, or of a blob that only the manifest names, changes no exit code.
We chose this because a lock of the same snapshot written on another machine names another run's manifest, which the local store lacks.
And a store that lacks part of a snapshot has not been damaged, while one whose bytes differ has.
What the lock's `context` records of the manifest, the one writer of a snapshot's directory, the journal's link, what `verify` requires, and its exit codes transcribe decisions we have made.
The manifest's form, name, and mode, when the writer is called, its order, its refusal of manifest bytes as a defect, and what a repeated `lock` keeps are proposed and not yet approved.
So are how `verify` reads its lock, with `input.file_refused` and `lock.too_large`, finds each item, and reads the store, its codes `verify.unexpected_id` and `store.manifest_mismatch`, its report's form, and that it imports no adapter.
So is the rule that the engine reads every lock through the core's one strict reading function, never through a path that skips the checks of the snapshot ID and the licensing ID.
We approve or change them with the engine milestone's batch of records.

## Context and Problem Statement

[ADR 0017](0017-lock-in-three-parts.md) keeps the lock's `content` pure by moving per-request retrievals out of it, into a retrieval manifest file in the snapshot's directory, and has `context` hold the manifest's name, row count, and SHA-256.
It left the manifest's format open.
The lock specification's section "`context`" makes `retrieval_manifest` an object of three members, or null when the run fetched nothing: `name`, the manifest's name; `rows`, an integer; and `sha256`, the digest of the file's bytes.
`content` names only the pinned artifacts, so the observed responses that a forward record set is built from, and the reads that planning needs, appear in a lock only through its manifest.
`gc` must keep every blob that a snapshot's run read ([ADR 0087](0087-catalog-version-2-and-referenced-set.md)), and `verify` should check them where it can.

[ADR 0082](0082-how-writers-build-a-lock.md) gives the store one writer of a snapshot's directory, which takes the lock's bytes, refuses them unless the strict lock reader accepts them, and builds the directory from the ID that the reader returns.
A refusal is a defect in provsnap, exit 1.
The same writer hard-links each successful run's journal into the snapshot's directory at `runs/<run_id>.jsonl` ([ADR 0079](0079-run-journal-file.md)).
[ADR 0082](0082-how-writers-build-a-lock.md) proposes that the writer keep an existing `snapshot.lock` that the reader accepts with the same ID, and leaves to the engine milestone whether a later valid lock replaces the first.
Its open question states the trade-off: the snapshot ID covers `content` alone ([ADR 0029](0029-determinism-scope.md)), so two runs of one recipe can give one ID while their `context` and, after an update of the license registry, their `licensing` differ.

[ADR 0026](0026-as-of-tiers.md) has `verify` report what is absent separately from what does not match, and exit 0 only when everything the lock names is present and matches; a difference in the local store is an integrity failure, exit 4.
[ADR 0013](0013-exit-codes-and-error-model.md) gives exit 5 to "Not rebuilt as locked", and [ADR 0070](0070-one-order-for-every-error-family.md) ranks drift last among the families.
Two cases press on these rules.
A lock of a snapshot written on another machine names that machine's run in `context`, so its manifest, `retrieval-<run_id>.jsonl` for a run ID that the local store never saw, is absent even from a store that holds every byte that `content` names.
And a store that lacks a pinned artifact or a table is incomplete, not damaged, so exit 4 would merge two outcomes that [ADR 0026](0026-as-of-tiers.md) separates.

The store's own reads bound how `verify` finds a blob.
A lookup of the store counts a blob as present only when its file has its row's size ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)), so a truncated blob would be reported absent, though its bytes are damaged.
The hashing read raises `store.blob_mismatch` for a file that is missing under its row, and deletes a damaged blob's revalidation rows before it raises, so that the next `lock` downloads it again.
Our threat model asks that `verify --expect-id` refuse a lock of another snapshot before any store or network access, and that an oversized lock be refused before its parsing completes.

So the question this record answers is what the retrieval manifest is, how it is placed beside its lock, what a second `lock` of one snapshot keeps, and what `verify` reads, requires, and exits with.

## Decision Drivers

- A third party can read a manifest with the standard library alone, as the blind verifier reads records.
- Every run of one snapshot keeps its own evidence, and no file whose name is an ID is rewritten.
- A lock of one snapshot written on another machine verifies against a store that holds what its `content` names.
- `verify` separates damaged from incomplete, in its report and in its exit code, so a CI job can tell each from success.
- `verify` changes nothing that a later `lock` relies on, sends no request, and refuses a hostile lock before it trusts any part of it.
- The report lists every item, not only the first failure.
- A snapshot's directory never holds a `snapshot.lock` whose manifest is missing because the writer stopped between them.

## Prior Art and Market

Tools that check stored bytes against a list of digests answer the same two questions: what to do with an entry whose file is missing, and what the exit status says.

- **GNU `cksum --check` and `sha256sum --check`:** the list holds one line for each file, of the checksum and the name of the file.
  "If any listed file cannot be opened or read, if any valid line has a checksum inconsistent with the associated file, or if no valid line is found, `cksum` exits with nonzero status" ([`cksum` common options](https://www.gnu.org/software/coreutils/manual/html_node/cksum-common-options.html)).
  `--ignore-missing` does not "fail or report any status for missing files", which "is useful when verifying a subset of downloaded files given a larger list of checksums".
  We read version 9.11 of the GNU core utilities in the installed copy.
- **Git:** `git fsck` reports `missing <type> <object>` for an object that is referred to but not present, and `hash mismatch <object>` for one whose hash does not match, which "indicates a serious data integrity problem" ([`git-fsck`](https://git-scm.com/docs/git-fsck)).
  We read Git 2.54.0 in the installed copy.
- **Nix:** `nix store verify` checks that the contents of each path match the hash "recorded in the Nix database" ([`nix store verify`](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-store-verify)).
  Its exit status is the sum of 1 "if any path is corrupted", 2 "if any path is untrusted", and 4 "if any path couldn't be verified for any other reason (such as an I/O error)".
  The command is marked experimental.
  We read Nix 2.34.9 in the installed copy.
- **Cargo:** how Cargo keeps an existing lockfile when it writes another, which bears on a repeated `lock`, is in [ADR 0082](0082-how-writers-build-a-lock.md).

| Tool | Damaged bytes | A listed file that is missing | Exit status |
| --- | --- | --- | --- |
| `sha256sum --check` | Reported failed | Reported failed, or skipped with `--ignore-missing` | Nonzero for either |
| `git fsck` | `hash mismatch` | `missing` | Nonzero for either |
| `nix store verify` | Corrupted | Not verified, as for an I/O error | A sum of 1, 2, and 4 |
| Provsnap's `verify` | `mismatch` | `absent` when `content` names it; reported only when only the manifest does | 4, then 5, then 0 |

Like `git fsck`, provsnap names missing and damaged apart, and like `--ignore-missing`, it tolerates the absence of what a run merely read, while it requires what the lock pins.
Unlike the sum of `nix store verify`, one exit code ranks the outcomes, as [ADR 0070](0070-one-order-for-every-error-family.md) ranks every failure.
The people who care are those who gate a CI job on `verify`, and those who receive a lock and a store from a colleague and must know whether the data are damaged or only incomplete.

## Considered Options

1. JSON Lines manifests named by run ID, the first valid lock kept, and a `verify` that requires what `content` names and checks the manifest when present, exiting 4, 5, or 0 (chosen).
2. The manifest in Parquet.
3. The manifest as one JSON document.
4. A later valid lock replaces the first.
5. Each run's lock kept as `runs/<run_id>.lock`.
6. `verify` requires the manifest.
7. `verify` requires the manifest when a flag asks for it.
8. An absent item exits 7, as a store failure.
9. An absent item exits 4, as an integrity failure.

## Decision Outcome

We chose option 1.
A JSON Lines file streams, and a reader with only the standard library can read it, as the blind verifier reads records.
A name per run lets every run of one snapshot keep its manifest beside the first lock, so keeping that lock loses no run's evidence, and no file whose name is an ID is ever rewritten.
Requiring what `content` names, and only checking the manifest, lets a lock of the same snapshot from another machine verify against a complete store, while a damaged manifest, or damaged bytes that it names, still fails.
Exit 5 keeps absent apart from mismatch in the code as well as in the report, and ranks below every mismatch, so a store that is both damaged and incomplete exits 4.

### Rules

#### Rules We Have Decided

- A run's per-request retrievals go to a retrieval manifest file in the snapshot's directory, and the lock's `context` records the manifest's name, row count, and SHA-256 ([ADR 0017](0017-lock-in-three-parts.md)), as the lock specification's section "`context`" sets out.
- One writer, the only code that writes under `snapshots/`, takes a lock's bytes, refuses them unless the strict lock reader accepts them, and builds the snapshot's directory from the ID that the reader returns; a refusal is a defect, exit 1 ([ADR 0082](0082-how-writers-build-a-lock.md)).
- The same writer hard-links each successful run's journal into the snapshot's directory at `runs/<run_id>.jsonl` ([ADR 0079](0079-run-journal-file.md), [ADR 0082](0082-how-writers-build-a-lock.md)).
- Every lock that provsnap reads, the one given to `verify` included, is read by the strict reader ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- `verify` requires what the lock's `content` names, the pinned artifacts and the record sets' tables.
  It checks the retrieval manifest that `context` names when that manifest is present, and a mismatch exits 4.
  It reports the manifest's absence without changing the exit code, so that a lock of the same snapshot written on another machine verifies against a complete store.
  This reads the rule of [ADR 0026](0026-as-of-tiers.md) that `verify` exits 0 only when "everything the lock names is present and matches" as everything that `content` names.
- `verify` reports what is absent separately from what does not match ([ADR 0026](0026-as-of-tiers.md)).
- When nothing that is present mismatches and something is absent, `verify` exits 5 with `verify.absent`, in the drift family, ranked last ([ADR 0070](0070-one-order-for-every-error-family.md)), so a mismatch still exits 4.
  The exit 5 of [ADR 0013](0013-exit-codes-and-error-model.md), "Not rebuilt as locked", also covers a store that lacks part of a snapshot.
- A blob whose bytes differ from its name is the integrity failure `store.blob_mismatch`, exit 4 ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
- `verify --expect-id` refuses a lock whose snapshot ID is not the one expected, as an integrity failure, exit 4, before any access to the store or the network.
- A lock larger than the cap of the lock specification's section "Strict Reading" is refused before its parsing completes, exit 2.
- Every URL that provsnap writes is redacted, in a manifest as in a lock or a report.

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The manifest's form.**
  A retrieval manifest is JSON Lines in UTF-8: one object on each line, in the canonical JSON of the lock specification's section "Canonical JSON", each line ending with a linefeed.
  The lines are sorted by `raw_sha256`, then by URL.
  Each object has the members `source`; `kind`, which is `pinned`, `observed`, or `planning`; `url`, redacted; `raw_sha256`; `content_sha256`; `size`; `content_encoding`; `artifact`, the pinned artifact's name, or null; `started_at`; and `finished_at`.
  The manifest lists every blob that the run read, pinned and observed artifacts and the reads that planning needed alike, so that `verify` and `gc` find each one.
- **Its name and mode.**
  A manifest is named `retrieval-<run_id>.jsonl`, by the run ID of [ADR 0078](0078-store-paths-location-and-run-id.md), and placed in the snapshot's directory with mode 0444, as `snapshot.lock` is, through a temporary file `tmp/manifest-<32 hexadecimal digits>` under the rules of [ADR 0073](0073-store-permissions-temporaries-and-modes.md).
  `rows` in `context` is the manifest's line count.
- **When the writer is called.**
  A run calls the snapshot writer once, after the lock's bytes have been read back through the strict reader, and hands it the lock's bytes and the manifest's bytes.
- **The writer's order.**
  The writer takes the manifest's name from the read-back lock's `context`, checks the manifest bytes' SHA-256 and line count against it, and refuses them and places nothing when either differs.
  A refusal is a defect in provsnap, an internal error, exit 1, as the refusal of a lock's bytes is ([ADR 0013](0013-exit-codes-and-error-model.md), [ADR 0082](0082-how-writers-build-a-lock.md)), since provsnap builds both the lock and the manifest.
  It then places the manifest, then `snapshot.lock` by the rule of a repeated `lock` below, then the journal's link, then the snapshot's catalog rows ([ADR 0087](0087-catalog-version-2-and-referenced-set.md)), so that no `snapshot.lock` stands without its manifest.
- **A repeated `lock`.**
  When the snapshot's directory holds a `snapshot.lock` that the strict reader accepts with the same snapshot ID, the writer keeps it; the new run's manifest is added beside it and its journal linked.
  The engine then writes the new run's lock bytes to the user's output file ([ADR 0090](0090-command-line-interface-and-python-api.md)).
  The stored lock thus keeps the first run's `licensing` and `context`, even after a later run under another registry, while every later run's manifest and journal stay beside it.
- **Every lock through `read_lock`.**
  The engine reads every lock, the read-back of one it has just written and the one given to `verify` alike, through the core's `read_lock`.
  It never reads one through `validate_lock` or `Lock.model_validate`, which skip the checks of both IDs, the snapshot ID and the licensing ID.
- **The file that `verify` reads.**
  `verify` reads its lock by the walk that the engine reads a recipe's files with: a regular file, opened by descriptor without following a link or waiting on a FIFO, read up to the lock specification's cap plus one byte.
  Any other file fails with `input.file_refused`, and a larger one with `lock.too_large`, each a usage error, exit 2, before parsing.
- **The expected ID.**
  With `--expect-id`, a lock whose snapshot ID differs fails with `verify.unexpected_id`, an integrity failure, exit 4, before `verify` opens the store.
- **A pinned artifact.**
  `verify` finds a pinned artifact's blob rows by its `content_sha256` in the catalog.
  With no row, or no file under any row, the artifact is `absent`; otherwise its file is read through the hashing read, and a wrong size or digest is a `mismatch`, `store.blob_mismatch`.
- **A table.**
  `verify` finds each record set's table by the record-set digest computed from the lock's record-set entry and its licensing entry.
  With no file, the table is `absent`, and a table that fails the verification of [ADR 0086](0086-record-set-tables.md) is a `mismatch`, with that record's codes.
- **The manifest.**
  When the manifest that `context` names is present in the snapshot's directory, an SHA-256 or a line count other than the lock's, or bytes that the manifest reader refuses, is a `mismatch`, `store.manifest_mismatch`, an integrity failure.
  Each row's blob that `content` does not name, an observed response or a read that planning needed, is then found by the row's `raw_sha256`, and its file is checked as a pinned artifact's is.
  The absence of the manifest, or of a blob that only the manifest names, is reported and changes no exit code.
- **No adapter.**
  `verify` imports no adapter: it recomputes digests from the store alone, which the lock specification's section "Unknown Sources and Transforms" allows for a source that the reader does not implement.
  So a lock that names a plugin's source verifies whether or not the plugin is installed, and the plugin's code never runs.
- **The report.**
  `verify` reports every item, not only the first failure, as `ok`, `absent`, or `mismatch`, naming each artifact by its name or its redacted URL and its digest, and each table by its record set's name.
- **The store, read only.**
  `verify` writes no journal, blob, partial download, or snapshot, creates no store, and sends no request.
  It holds the store lock shared ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), and its open of the catalog migrates an older version, as every open does ([ADR 0074](0074-catalog-checked-open-and-connection.md)).
  Its hashing read may delete a damaged blob's revalidation rows before it raises, which lets the next `lock` heal the blob ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
  A missing store root leaves every item absent, and a missing catalog every blob, since only the catalog maps a content digest to a blob.
  The report then names the store's location and `provsnap store rebuild`, so that a mistyped location reads as one and not as drift.

### Consequences

- Good: a manifest can be read, line by line, with any JSON parser, and every run of one snapshot keeps its own.
- Good: `gc` and `verify` see every blob that a run read, observed responses and planning reads included.
- Good: a lock of the same snapshot from another machine verifies against a store that holds what its `content` names.
- Good: a CI job tells damaged data, exit 4, from an incomplete store, exit 5, and both from success.
- Good: `verify` with an expected ID refuses a substituted lock before it reads anything else.
- Bad: the stored `snapshot.lock` keeps the first run's `licensing` and `context`, so after an update of the license registry the store's copy shows the older verdict, while the user's output file shows the newer one.
- Bad: a store that lacks a manifest exits 0, so a damaged observed blob is caught only when its manifest is present.
- Bad: each run of one snapshot adds a manifest and a journal link that only `gc` of the snapshot's directory, which no milestone yet plans, could remove.
- Neutral: `verify` can change the catalog, by its migration and by the revalidation rows of a damaged blob, so "read only" means that it adds nothing to the store's content.
- Risk: a reader that took the manifest of the stored lock as the only manifest of a snapshot would miss the later runs' manifests; `gc` reads every manifest in the directory for this reason ([ADR 0087](0087-catalog-version-2-and-referenced-set.md)).

### Confirmation

The engine milestone's tests check these rules, those proposed for approval among them; none of them exists yet on `dev`, and each arrives with the code it tests.

- The snapshot writer's tests check that manifest bytes whose digest or line count is not the lock's are refused with nothing placed, and that a failure at each step of the writer leaves no `snapshot.lock` without its manifest.
  They also check that a repeated `lock` keeps the first `snapshot.lock` and adds the second manifest and journal link.
- The manifest's tests read a manifest with the standard library's JSON parser alone and check its order, its members, and that it lists the pinned, observed, and planning blobs of a run.
- The end-to-end tests run `lock` and then flip one byte of each blob in turn, of the manifest, and of a data page of each table: each `verify` exits 4 and names that item and no other.
  A truncated pinned blob exits 4 as a `mismatch`; a deleted pinned blob and each deleted table exit 5 as `absent`; a deleted manifest, or a deleted observed blob, exits 0 and is reported `absent`.
- The lock of the same recipe from a second home, verified against the first home's store, exits 0 and reports its manifest `absent`.
- `--expect-id` with another ID exits 4 with no store opened, under a store location that would fail to open; an oversize lock and a FIFO given as the lock exit 2 at once.
- A missing store root reports every item absent with the store's location, exits 5, and creates nothing, and a catalog of version 1 is migrated.
- A lock that names the source of a plugin that is not installed verifies.

## Pros and Cons of the Options

### JSON Lines Manifests by Run, the First Lock Kept, and `verify` Requiring What `content` Names

The rules above.

- Good, because the manifest is readable with the standard library, streams, and keeps one file per run.
- Good, because a lock from another machine verifies against a complete store.
- Bad, because the stored lock's `licensing` and `context` can be older than the latest run's.

### The Manifest in Parquet

- Good, because it is compact and typed.
- Bad, because a reader needs pyarrow, so a verifier with only the standard library could not read it.

### The Manifest as One JSON Document

- Good, because it is easy to read whole.
- Bad, because a reader holds it whole in memory, and a run of millions of reads makes it large.

### A Later Valid Lock Replaces the First

- Good, because the store shows the latest run's `licensing` and `context`.
- Bad, because a file whose name is an ID would be rewritten, and the first run's manifest would stay beside a lock that no longer names it.

### A Lock Kept for Each Run

- Good, because it keeps a full history of every run's lock.
- Bad, because it adds a second kind of lock, which [ADR 0078](0078-store-paths-location-and-run-id.md) and [ADR 0079](0079-run-journal-file.md) do not have.

### `verify` Requires the Manifest

- Good, because every observed blob would be required.
- Bad, because a lock of the same snapshot from another machine names a manifest that the local store never had, so it would fail against a complete store.

### `verify` Requires the Manifest When a Flag Asks

- Good, because a user who holds the very store that wrote the lock could ask for the stronger check.
- Bad, because it adds a flag whose failure is the same `absent` that the report already shows, and two meanings of success.

### An Absent Item Exits 7

- Good, because the store is where the item is missing.
- Bad, because the store has not failed: it opened and answered, and exit 7 is for a store that cannot be used.

### An Absent Item Exits 4

- Good, because a CI job would see one failure code.
- Bad, because it merges absent with mismatch, which [ADR 0026](0026-as-of-tiers.md) separates, so a job could not tell an incomplete store from damaged data.

## Open Questions and Further Research

- Should the store's `snapshot.lock` follow a later run, after an update of the license registry changes the verdict?
  The first registry update in the provider milestones will show whether users read the store's copy or their own output file (research priority: medium).
- Should a later milestone's `verify` take a manifest of its own choosing, such as the one that its own run wrote, so that observed blobs are required where they can be?
  Reports from users who gate CI on `verify` would show whether the tolerance hides real damage (research priority: low).
- How large do manifests grow for the largest runs, such as a full ChEMBL release, and does their sort fit in memory?
  A measurement in the ChEMBL milestone would tell us (research priority: medium).
- When can old manifests and journal links of one snapshot be removed?
  The record that lets `gc` remove a snapshot's files would decide (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes, exit 5 among them.
- [ADR 0017](0017-lock-in-three-parts.md): the retrieval manifest and what `context` records of it.
- [ADR 0026](0026-as-of-tiers.md): what `verify` reports and when it exits 0.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): the strict reader that every lock goes through.
- [ADR 0029](0029-determinism-scope.md): the snapshot ID covers `content` alone.
- [ADR 0070](0070-one-order-for-every-error-family.md): drift ranked last.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the hashing read, `store.blob_mismatch`, and the rule by which a lookup treats a blob of the wrong size as absent.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): modes and temporary names.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog's open, which migrates.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the run ID and the snapshot's directory.
- [ADR 0079](0079-run-journal-file.md): the journal and its link from the snapshot's directory.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store lock that `verify` holds shared.
- [ADR 0082](0082-how-writers-build-a-lock.md): the one writer of a snapshot's directory, and the open question of a repeated `lock`.
- [ADR 0086](0086-record-set-tables.md): the verification of a table and its codes.
- [ADR 0087](0087-catalog-version-2-and-referenced-set.md): the snapshot's rows, and the manifests that `gc` reads.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the commands, the user's output file, and the codes.

## References

1. [cksum common options](https://www.gnu.org/software/coreutils/manual/html_node/cksum-common-options.html), options `--check` and `--ignore-missing`.
   Free Software Foundation, manual of the GNU core utilities 9.11, read in the installed copy.
   Accessed 2026-12-07.
2. [git-fsck](https://git-scm.com/docs/git-fsck).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-07.
3. [nix store verify](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-store-verify).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-07.
