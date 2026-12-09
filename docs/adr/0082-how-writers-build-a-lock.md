# ADR 0082: A Snapshot's Lock Reaches the Store Only Through One Writer That Reads It Back Strictly, with no Syntax Guard on How Its Parts Are Built

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

The store writes a snapshot's `snapshot.lock` through one function that takes the lock's bytes, refuses them unless provsnap's strict lock reader accepts them, and builds the snapshot's directory from the snapshot ID that the reader returns.
A refusal is a defect in provsnap, an internal error with exit 1, because provsnap built those bytes itself.
No syntax guard governs where the lock's parts are built: every rule of the lock, its file-name rules included, binds every lock that reaches the disk because the writer runs the same reader that later verifies the lock.
This record transcribes decisions we have made, and proposes these rules for approval with the store milestone's review batch.
The writer's temporary name, its directory's name, and the mode of `snapshot.lock` follow the proposals of [ADR 0078](0078-store-paths-location-and-run-id.md) and [ADR 0073](0073-store-permissions-temporaries-and-modes.md).
An existing `snapshot.lock` of the same ID is kept only when it is a valid lock of that ID, and a `sync` whose rebuild matches registers its snapshot by handing the writer the user's lock.

## Context and Problem Statement

A lock is read as hostile input, through fixed steps in a fixed order ([ADR 0028](0028-lock-versioning-and-strict-reading.md)): a size cap, strict UTF-8, a strict JSON parser, the `snapshot_id` check, and strict model validation.
Some of a lock's strings become paths.
An artifact's `name` and the retrieval manifest's `name` must be file names, which the lock specification's section "Artifacts" under "The Lock Document" defines, and two artifacts of one source must not have names that are equal after ASCII lowercasing.
Our threat model asks that every path provsnap writes be built from validated digests or from names that pass a fixed ASCII grammar.

In provsnap's lock module, those file-name rules are checked after every other rule of the lock, by the functions that validate a whole lock, and not by the models of the lock's parts.
The models of the parts, such as an artifact, check a `name` only as a string, and their documentation says so.
A draft of the code therefore added a test guard that forbade building an artifact, the lock's `content`, the retrieval manifest, or its `context` anywhere but in the lock module.
The guard meant that a part with an unsafe name could not reach a writer without the lock's checks.
No decision record held that rule, and a review found ways around it, so we removed the guard and its self-tests and kept the parts' documentation.
We left the store milestone, M2b, to decide how writers build a lock, with a guard only if a record came with it.

The store is the first writer.
[ADR 0037](0037-store-and-catalog-consistency.md) keeps locks under `snapshots/`, and a snapshot's directory is named by its snapshot ID ([ADR 0078](0078-store-paths-location-and-run-id.md)).
The engine milestone's `lock` writes a new lock there.
[ADR 0026](0026-as-of-tiers.md) says that "`sync` never writes a lock", and that when a rebuild finds drift, "Nothing is registered under the lock's snapshot ID".
We read this as having a `sync` whose rebuild matches the lock register its snapshot, and this record proposes how.
Bundles and exports, in later milestones, write locks elsewhere.

So the question this record answers is how provsnap makes sure that every lock it writes into the store obeys every rule of the lock, its file-name rules among them.

## Decision Drivers

- Every lock that reaches the disk obeys every rule of the lock, the file-name rules included, whichever code built it.
- The check rests on the reader that later verifies the lock, not on a second copy of the lock's rules.
- The check holds however the calling code is written, and cannot be avoided by building a part another way.
- A lock that provsnap itself built and then refuses is reported as provsnap's defect, apart from a user's malformed lock.
- One place writes a snapshot's directory, so its name always comes from a checked ID.
- No rule binds the code unless a decision record holds it.

## Prior Art and Market

Tools that write content which their own readers will check later differ in where they enforce the readers' rules.

- **Git:** `git hash-object` computes an object's ID and, with `-w`, writes the object into the database ([`git-hash-object`](https://git-scm.com/docs/git-hash-object)).
  Only `--literally` lets it write an object "which might not otherwise pass standard object parsing" or the checks of `git fsck`.
  The manual calls that option "Useful for stress-testing Git itself or reproducing characteristics of corrupt or bogus objects encountered in the wild".
  The checker, `git fsck`, reports an object whose hash does not match as "a serious data integrity problem" ([`git-fsck`](https://git-scm.com/docs/git-fsck)).
- **Ruff's banned-API rule:** A rule on how code is written, which bans modules or members project-wide ([`banned-api` (`TID251`)](https://docs.astral.sh/ruff/rules/banned-api/)).
  Its documentation says it "is only meant to flag accidental uses, and can be circumvented via eval or importlib".
- **RFC 9413:** for protocols, "Tolerating unexpected input instead conceals problems", and "Intolerance toward violations of specification improves feedback for new implementations in particular" ([RFC 9413](https://www.rfc-editor.org/rfc/rfc9413)).
- **Cargo:** when Cargo writes a lockfile in a newer format, "If an old version of lockfile already exists, it will stay as-is" ([Cargo `ResolveVersion`](https://doc.rust-lang.org/stable/nightly-rustc/cargo/resolver/enum.ResolveVersion.html)).

| Tool | Where the reader's rules are enforced on a write | How the check is avoided |
| --- | --- | --- |
| Git's objects | When the object is written | `--literally`, for tests and reproductions |
| A syntax rule such as Ruff's `TID251` | In the source code that builds the value | `eval`, `importlib`, or another route the rule cannot see |
| Provsnap's `snapshot.lock` | When the lock's bytes are written, by the strict reader | Not at all: a refusal is a defect |

Provsnap follows Git: the writer refuses what the reader would refuse.
The people who care are those who cite a lock and those who verify it later, such as a journal's reviewers or a company's computational group.
They rely on every lock in a store having passed the same reader that their own provsnap runs.

## Considered Options

1. One writer that writes only bytes that the strict reader accepts, and builds the directory from the ID the reader returns, with no syntax guard (chosen).
2. A syntax guard that forbids building the lock's parts outside the lock module.
3. Both the writer's check and the syntax guard.
4. A writer that serializes the lock model it is handed, trusting its caller.

## Decision Outcome

We chose option 1.
Running the strict reader on the bytes about to be written applies every rule of the lock, in the order that [ADR 0028](0028-lock-versioning-and-strict-reading.md) fixes, at the one point every lock passes on its way to the disk, whatever code built it.
The reader is the same one that later verifies the lock, so the rules exist once.
Building the directory from the ID that the reader returns, rather than from one the caller supplies, ties the directory's name to the lock's own `content`.
A syntax guard would check how code is written rather than what it writes, and the one we had was found to have gaps; with the writer's check in place, it would add rules without adding a guarantee.

### Rules

#### Rules We Have Decided

- The store writes `snapshot.lock` through one function, the one writer of a snapshot's directory, which takes the lock's bytes.
- The writer refuses the bytes unless provsnap's strict lock reader accepts them, so that every rule of the lock, the file-name rules of the lock specification included, binds every lock that reaches the disk.
- The writer builds the snapshot's directory from the snapshot ID that the reader returns, never from an ID its caller supplies.
- A refusal is a defect in provsnap: an internal error, exit 1 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- No syntax guard governs where the lock's parts are built; each part's model checks a name only as a string, and the lock's file-name rules check it when the whole lock is validated.
- The writer writes `snapshot.lock` by the four steps of [ADR 0037](0037-store-and-catalog-consistency.md).
- The same writer makes the hard link of each successful run's journal in the snapshot's directory ([ADR 0079](0079-run-journal-file.md)).
- The engine milestone's `lock` hands the writer the bytes of a new lock.
- The catalog's rows for snapshots are the engine milestone's ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- The writer writes `snapshot.lock` under the temporary name `tmp/snapshot-<32 hex digits>`, and sets its mode to 0444 before its sync, as [ADR 0078](0078-store-paths-location-and-run-id.md) and [ADR 0073](0073-store-permissions-temporaries-and-modes.md) propose.
- The writer names the snapshot's directory by the 64 hexadecimal digits of the snapshot ID, as [ADR 0078](0078-store-paths-location-and-run-id.md) proposes.
- When a `snapshot.lock` of the same snapshot ID exists, the writer keeps it, and writes nothing over it, only when the strict reader accepts it and returns the same snapshot ID.
  Otherwise, it replaces the file by the four steps of [ADR 0037](0037-store-and-catalog-consistency.md), as a promotion heals a blob ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
  It links the new run's journal in either case, and the engine milestone's specification decides whether a later valid lock replaces the first.
- A `sync` whose rebuild matches the lock registers the snapshot under the lock's ID by handing the writer the bytes of the user's existing lock, which the writer reads back strictly like any other.
  This reads the rule of [ADR 0026](0026-as-of-tiers.md) that, on drift, "Nothing is registered under the lock's snapshot ID".
  It writes no lock in the sense of that record, where "`sync` never writes a lock" and "Capturing a new upstream state is the job of `lock`", since the lock it registers is the user's own.

### Consequences

- Good: a lock with an unsafe name never reaches the store's disk, whichever code built it, and no name from a lock becomes a path before the whole lock has passed.
- Good: the lock's rules live in one reader, which the known-answer vectors of [ADR 0016](0016-normative-specification-and-blind-verifier.md) test, and which differential tests compare with the blind verifier, a second implementation written from the specification alone.
- Good: a refusal is reported as provsnap's own defect, so a user is never told that a lock they did not write is malformed.
- Bad: every write reads the lock again, at the cost of a strict read of up to the reader's size cap.
- Bad: code elsewhere can still build a lock's parts with unsafe names in memory, since only a write through the store's writer is checked.
  The bundles and exports of later milestones need writers of their own that follow the same rule.
- Neutral: the four parts' documentation, which says that their names are checked by the lock's file-name rules and not by the parts, stays as it is.
- Risk: a defect in the reader would pass a bad lock to the disk; the vectors and the differential tests against the blind verifier are what would catch it.

### Confirmation

- The store milestone's tests check the rules that bind it, those proposed for approval among them.
- `tests/unit/store/test_snapshots.py` writes the golden lock of `tests/golden/` and reads it back, read-only, from the directory named by its snapshot ID's 64 digits.
  A lock that the reader refuses, among the vectors of the lock specification, is refused with an internal error, exit 1, and leaves nothing in `snapshots/`.
  The lock is made read-only and synced before its rename, and its directory synced after it.
  A run's journal is linked into the snapshot's directory and survives the removal of `runs/<run_id>/`.
  A second write of a lock with the same ID keeps the first `snapshot.lock` and links the second run's journal, and an existing `snapshot.lock` that the reader refuses, or that gives another ID, is replaced.
  A link in place of the lock is refused, and so is another file in place of a journal's link.
- `tests/unit/store/test_files_writing.py` checks that a snapshot's lock lands in its own directory, made with the store's mode, and `tests/unit/store/test_layout.py` that the directory's name is the snapshot ID's 64 digits.
- No test checks yet that the engine milestone's `lock` and `sync` hand the writer their bytes, since those commands arrive with that milestone.
  Nor does any test check that the engine milestone adds the catalog's rows for snapshots; the pinned schema of version 1 holds none ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).
- The store milestone's review shows the refusal test failing when the writer writes a lock without reading it.
- No test checks that the writer is the only code that writes into `snapshots/`; the review of each batch does.

## Pros and Cons of the Options

### One Writer That Reads the Lock Back, with no Syntax Guard

The rules above.

- Good, because every lock on the disk has passed the strict reader, however it was built.
- Good, because the lock's rules exist once.
- Bad, because each write costs a strict read, and only writes through this writer are checked.

### A Syntax Guard on Where the Parts Are Built

A test guard forbids building an artifact, `content`, the retrieval manifest, or `context` outside the lock module.

- Good, because unsafe parts would be stopped where code builds them, before any writer.
- Bad, because a rule on how code is written can be avoided by code it does not see, and ours was found to have gaps.
- Bad, because it would add a second statement of where the lock's rules apply, apart from the rules themselves.

### Both the Writer's Check and the Guard

The writer reads the lock back, and the guard also stands.

- Good, because a mistake would meet two checks.
- Bad, because the guard adds no guarantee that the writer's check does not already give, and costs its own self-tests and exceptions.

### A Writer That Trusts the Model It Is Handed

The writer serializes the lock model it receives and writes it.

- Good, because nothing is read twice.
- Bad, because a model whose parts were built outside the lock's validation could carry an unsafe name to the disk.

## Open Questions and Further Research

- Should a later valid lock of the same snapshot replace the first `snapshot.lock`?
  The snapshot ID covers the lock's `content` alone ([ADR 0029](0029-determinism-scope.md)), so two runs of one recipe can give one ID while their `context` and, after a license registry update, their `licensing` differ.
  Keeping the first lock keeps a stale `licensing`, replacing it loses the first run's `context`, and refusing fails a run that succeeded.
  The proposed rule above keeps the first, which loses nothing, since every run's journal stays linked, and the engine milestone's specification decides (research priority: medium).
- Should the writers of bundles and exports, in later milestones, follow the same rule, writing only what a strict reader of their format accepts?
  Each of those milestones' specifications decides, and a record comes with each (research priority: low).
- Would a guard on where the lock's parts are built still earn its cost once several writers exist?
  A review of the writers after the bundle and export milestones would tell us (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 1 for an internal error, which a refusal is.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the vectors and the blind verifier that check the reader.
- [ADR 0017](0017-lock-in-three-parts.md): the lock's three parts, `content`, `licensing`, and `context`.
- [ADR 0026](0026-as-of-tiers.md): `sync`, which "never writes a lock" and registers nothing under the lock's snapshot ID on drift, from which this record reads how a matching rebuild registers its snapshot.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): the strict reader that the writer runs.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID covers, which leaves the open question above.
- [ADR 0037](0037-store-and-catalog-consistency.md): the four-step write and the place of locks under `snapshots/`.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the heal of a blob, which the writer follows when it replaces an existing `snapshot.lock`.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the mode of `snapshot.lock`, which it proposes.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the names of a snapshot's directory and of the temporary file, which it proposes.
- [ADR 0079](0079-run-journal-file.md): the journal that the writer links into a snapshot's directory.
- [ADR 0081](0081-record-set-tables-land-in-m3a.md): the catalog's rows for snapshots, which the engine milestone adds.

## References

1. [git-hash-object](https://git-scm.com/docs/git-hash-object).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
2. [git-fsck](https://git-scm.com/docs/git-fsck).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
3. [banned-api (TID251)](https://docs.astral.sh/ruff/rules/banned-api/).
   Astral, Ruff documentation, Ruff 0.17.6.
   Accessed 2026-11-28.
4. [RFC 9413: Maintaining Robust Protocols](https://www.rfc-editor.org/rfc/rfc9413).
   Thomson and Schinazi, IETF, June 2023.
   Accessed 2026-11-28.
5. [ResolveVersion in cargo::resolver](https://doc.rust-lang.org/stable/nightly-rustc/cargo/resolver/enum.ResolveVersion.html).
   The Cargo team, internal API documentation.
   Accessed 2026-11-28.
