# ADR 0080: Runs Share the Store Lock and Wait out `gc`, Which Removes Only Old Blobs That Snapshots Do Not Reference and Old Temporary Files, and a Catalog That Cannot Be Used Is Rebuilt Only When Asked

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

Every run holds the store lock shared, and a run that finds it held exclusively waits without a time limit, after a notice that it waits for another provsnap process.
It tries again every 50 milliseconds, and Ctrl-C cancels the wait.
`gc` and the rebuild of the catalog take the lock exclusively; `gc` runs only when asked, and removes blobs that no snapshot references and temporary files, each only once it is older than a grace period of 14 days.
A damaged catalog, or one from a newer provsnap, is refused with `store.catalog_unusable`, and a missing one is created empty.
The rebuild, which restores every blob row but leaves out the encodings a blob was served with, is an operation the user asks for.
This record also fixes the store's numbers.
It proposes, for approval with the store milestone's review batch, how `gc` is split into a pure selection and its removals, and that `gc` takes the set of referenced blobs from its caller.
The proposals also keep journals and odd files, have `gc` and the rebuild fail at once when a run holds the lock, and send a run's notice to a callable that its caller passes.
They have every operation that opens the store hold the lock shared, open `store.lock` for reading and writing, and remove a blob's row before its file.
They also have the rebuild refuse anything but a regular file at `catalog.sqlite` before any work.
They give the rebuild's swap, which merges the old catalog's log before it removes the side files, and the mode 0600 of a private store's rebuilt catalog.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) set the store's rules for concurrency and repair.
Every run holds a shared `flock` on the store, and `gc` takes it exclusively; `gc` also skips anything newer than a grace period, as `git gc` does; nothing is deleted implicitly, and `gc` removes blobs that no snapshot references, only when asked.
The catalog is an index that can be rebuilt from the files, files are written before their rows, and a row whose file is missing or has the wrong size is never trusted.
That record left open how long the grace period is, and whether the catalog runs with `synchronous=FULL` or `NORMAL`.
It left other points to the store milestone, M2b: what a run does when it finds the lock held, what the rebuild does with files it cannot index, and what a run does with a catalog it cannot use.

[ADR 0013](0013-exit-codes-and-error-model.md) lists "a locked store" among the store failures behind exit 7, but says nothing of waiting.
The network edge already answers the same question for hosts in the other direction.
Time spent waiting for a host's lock does not count toward a request's deadline ([ADR 0063](0063-host-lock-in-a-per-user-location.md), [ADR 0064](0064-politeness-numbers.md)), so a busy host slows a run and never fails it.
A `gc` of a large store, or a rebuild, which hashes every blob, can hold the store lock for a long time.

The catalog also records more than [ADR 0037](0037-store-and-catalog-consistency.md) named.
[ADR 0032](0032-httpx2-behind-one-transport-module.md) keeps each blob as served and has the catalog record its content encoding, which cannot be rebuilt from the files, since the bytes on disk do not say whether a host served them with a content encoding.
The revalidation rows of [ADR 0077](0077-revalidating-stored-files.md), which hold the ETag a file was served with, cannot be rebuilt either.

Three facts about the platform bear on the lock.
The Linux [`flock(2)`](https://man7.org/linux/man-pages/man2/flock.2.html) page says that on NFS, since Linux 2.6.12, locks are emulated as byte-range locks over the whole file, and that "in order to place an exclusive lock, the file must be opened for writing".
In a probe on Linux, two processes held a shared `flock` on one file at once, an exclusive request with `LOCK_NB` then failed with `BlockingIOError` (`EAGAIN`), and after both holders were killed with `SIGKILL` the exclusive request succeeded.
In another, `PRAGMA quick_check` of a catalog of 2,000,000 blob rows (696 MB) took 0.32 seconds, and a progress handler interrupted it at once, so checking a catalog at every open is neither long nor beyond cancellation.

Four facts about SQLite bear on the rebuild's swap, from our probes on SQLite 3.54.1, which the locked interpreters link.
A write-ahead log that a killed process left beside a database holds transactions that the database's own file lacks.
When the last connection to the database closes after it has read the database, it applies the log to the file and removes it, while a connection that closes before its first read leaves the log in place.
SQLite treats a rollback journal beside a database as hot when its first byte is not zero, and ignores, and leaves in place, one whose first byte is zero.
It plays a hot journal back into the file, and removes it, at the first read after an open.
A hot journal that another database left, placed beside a catalog, was played back into the catalog's file at the first read after its next open, and the catalog then read as malformed.

So the question this record answers is how runs, `gc`, and the rebuild share the store, what `gc` removes, what a rebuild restores, what a run does with a catalog it cannot use, and which numbers fill the blanks that [ADR 0037](0037-store-and-catalog-consistency.md) left.

## Decision Drivers

- `gc` never deletes a file that a running process still needs.
- A long `gc` or rebuild slows the runs started meanwhile, and never fails them.
- `gc` and the rebuild, which the user starts, never wait without end behind a stream of runs.
- Nothing is deleted that the user did not ask to delete, and a crash at any step leaves no catalog row without its file.
- A damaged catalog is never used, and never replaced without the user's word.
- A rebuilt catalog equals the one it replaces, apart from what the files cannot tell.
- The rule that chooses what `gc` removes can be tested without a disk, and mutation-tested.
- Each number that the store needs is fixed once, with a reason or a precedent.

## Prior Art and Market

Content-addressed stores collect garbage under different rules for concurrency, age, and repair.

- **Git:** `git gc` prunes loose objects older than two weeks by default, a grace period that the setting `gc.pruneExpire` overrides and that "helps prevent corruption" when `git gc` runs beside another process that writes to the repository ([`git-gc`](https://git-scm.com/docs/git-gc)).
  It admits that this falls short: "users who run commands concurrently have to live with some risk of corruption (which seems to be low in practice)".
  Its `--force` option runs `git gc` even when another `git gc` may be running on the repository, and common commands that create objects run `git gc` themselves when the repository has grown substantially.
- **Git's checker:** `git fsck` "Verifies the connectivity and validity of the objects in the database" and prints what it finds ([`git-fsck`](https://git-scm.com/docs/git-fsck)).
  It reports `hash mismatch <object>`, which "indicates a serious data integrity problem", and dangling objects, which `--lost-found` writes into `.git/lost-found/`.
- **Nix:** `nix-store --gc` deletes "all paths in the Nix store not reachable via file system references from a set of 'roots'", and `--print-dead` prints the paths it would delete ([`nix-store --gc`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/gc)).
  With `min-free` set, Nix "performs a garbage-collection" when the free space in `/nix/store` falls below that value during a build, and "A value of 0 (the default) disables this feature" ([`nix.conf`](https://nix.dev/manual/nix/2.34/command-ref/conf-file)).
- **`uv`:** "`uv` blocks cache-modifying operations while other `uv` commands are running" ([`uv` cache](https://docs.astral.sh/uv/concepts/cache/)).
- **DVC:** `dvc gc` "doesn't do anything unless one or a combination of scope options are provided" ([`dvc gc`](https://doc.dvc.org/command-reference/gc)).
- **`flock(1)`:** The command waits by default: "if the lock cannot be immediately acquired, flock waits until the lock is available" ([`flock(1)`](https://man7.org/linux/man-pages/man1/flock.1.html)).
  Its `-n` option makes it "Fail rather than wait", and `-w` makes it fail if the lock "cannot be acquired within seconds".
- **SQLite:** in WAL mode, `synchronous=NORMAL` "is always consistent" and "does lose durability" ([SQLite pragmas](https://www.sqlite.org/pragma.html#pragma_synchronous)).

| Tool | When collection runs | Grace period | Collection and other users | Index check or repair |
| --- | --- | --- | --- | --- |
| git | When asked, and automatically when the repository has grown | 2 weeks by default | Runs alongside them, with "some risk of corruption"; one `git gc` at a time unless forced | `git fsck` reports mismatches and dangling objects |
| Nix | When asked, or during a build below `min-free` (off by default) | None; what the roots reach is kept | Roots, including those of running processes | Not covered here |
| `uv` | When asked | Not stated in the cited page | Cache-modifying operations are blocked while other commands run | Not covered here |
| DVC | When asked, with explicit scopes | None stated | A shared cache can break other projects | Not covered here |
| Provsnap | Only when asked | 14 days | Runs share the lock and wait; `gc` takes it alone and fails at once if a run holds it | The rebuild skips and reports what it cannot index; a damaged catalog is refused |

Provsnap takes git's grace period of two weeks and its habit of reporting what it cannot use, and closes the race that the manual of Git admits with a lock, as `uv` does.
The people who care are researchers on clusters, whose shared stores see several runs at once and whose `gc` runs while others work, and anyone who must trust that a store's cleanup never removed a blob that a lock still needs.

## Considered Options

1. Runs wait for the lock, maintenance fails at once when it is held, `gc` selects by a pure rule and removes a row before its file, and a catalog is rebuilt only when asked (chosen).
2. A run fails at once when it finds the lock held.
3. A run waits for the lock up to a time limit, then fails.
4. `gc` and the rebuild also wait for the lock.
5. A run that finds a catalog it cannot use rebuilds it itself.
6. A rebuild that stops at the first file it cannot index, or deletes it.
7. A rebuild in place, which empties the old catalog and fills it again.

## Decision Outcome

We chose option 1.
A run that waits, as a run waits for a busy host, turns a long `gc` or rebuild into a delay rather than a failure, and the notice tells the user why the run is not moving.
`gc` and the rebuild are the user's own commands, so they fail at once and say why, rather than wait behind runs that may keep the lock shared for hours.
The lock closes, on a local filesystem, the race that the manual of Git admits, and the grace period of two weeks, the default of Git, still protects recent files from a process that holds no lock.
Removing a blob's row before its file, as a promotion writes the file before the row, means no crash leaves a row without its file, but for the residual of the rebuild's swap.
Refusing a damaged catalog, rather than rebuilding it in passing, keeps every deletion and every rebuild in the user's hands, as [ADR 0037](0037-store-and-catalog-consistency.md) asks.
A rebuild into a new file, swapped in by the four steps of [ADR 0037](0037-store-and-catalog-consistency.md), leaves a usable catalog whatever step a crash interrupts.

### Rules

#### Rules We Have Decided

- Every run holds a shared `flock` on the store's lock file from its opening to its close; `gc` and the rebuild hold it exclusively ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A run that finds the lock held exclusively waits with no time limit, after a notice that it waits for another provsnap process.
  It tries again every 50 milliseconds through the `Clock` port of [ADR 0008](0008-pure-core-behind-six-ports.md), and Ctrl-C cancels the wait, so a long `gc` or rebuild slows runs and never fails them.
- `gc` runs only when the user asks for it, and nothing in the store is deleted implicitly ([ADR 0037](0037-store-and-catalog-consistency.md)).
- `gc` removes a blob that no snapshot references once its file is older than the grace period, and removes a temporary file once it is older than the grace period, a partial download that a run kept to resume included ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
- The catalog records each pair of a blob and a content encoding that it was served with.
  A rebuild restores every blob row and leaves those pairs out, as it leaves out the revalidation rows of [ADR 0077](0077-revalidating-stored-files.md), and the test of a deleted catalog compares every column but those.
- A damaged catalog, one that fails `PRAGMA quick_check` or whose schema is not the one its version names, and a catalog from a newer provsnap are refused with `store.catalog_unusable`, a store error with exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- A missing catalog is created empty.
- The rebuild is an explicit operation under the exclusive store lock, whose command the engine milestone, M3a, names.
- The rebuild creates and checks its new catalog as any catalog is created and checked ([ADR 0074](0074-catalog-checked-open-and-connection.md)).
  The new catalog becomes the catalog, so it is created with the catalog's mode for the store's kind ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), 0660 in a store declared shared, and its side files follow it.
- The store's numbers are these:
    - The grace period of `gc` is 14 days.
    - The catalog runs with `synchronous=NORMAL`.
    - A busy catalog is tried again every 50 milliseconds, up to 60 seconds, and then fails with `store.locked`.
    - A temporary file's name is drawn at most 8 times before the store fails with `store.unusable`.
    - The catalog's progress handler polls for cancellation every 10,000 steps of SQLite's virtual machine.
    - The journal's queue holds 10,000 events ([ADR 0079](0079-run-journal-file.md)).
    - A run waiting for the store lock tries again every 50 milliseconds.

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- The rule that selects what `gc` removes is a pure function, in `src/provsnap/_store/gc.py`, of the store's listings, the set of referenced `raw_sha256` values, the wall time, and the grace period; [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md) decides that its tests open no file.
  `src/provsnap/_store/maintenance.py` carries out the removals of `gc` and the rebuild under the exclusive lock, and their commands are the engine milestone's.
- `gc` takes the set of `raw_sha256` values that the snapshots reference from its caller.
  Observed artifacts are recorded only in the retrieval manifest, whose format [ADR 0017](0017-lock-in-three-parts.md) leaves open, and that format is the engine milestone's, since its `lock` writes the manifest.
- `gc` never removes a journal: nothing in `runs/` or `snapshots/` is removed, and no link is followed or removed through.
- `gc` and the rebuild fail at once with `store.locked` when any run holds the store lock.
- The notice that a run waits for the lock goes once, before the first retry, to a callable that the run's caller passes, and the engine milestone's command-line interface prints it.
- Every operation that opens the store holds the store lock shared, one that only reads included, because `gc` could otherwise delete a blob while it is read.
- The store lock's file is opened for reading and writing, so that an exclusive lock can be placed where `flock` is emulated with byte-range locks.
- Every blob row has its file at every point: a promotion writes the file before its row, and `gc` deletes a blob's row, with its encoding rows and its revalidation rows in the same transaction, before the file.
  A crash between the two then leaves a file without a row, which the next `gc` removes again.
  A row whose file is missing is still never trusted, as a second line; a partial download's row may lose its file for a moment during a promotion, and is deleted when it is met.
  The one exception is the residual of the rebuild's swap, below.
- The rebuild indexes what is valid and deletes nothing.
  A blob whose file fails its hash gets no row, and is left for the next promotion of its digest to heal ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
  A name that is not 64 hexadecimal digits, a file under the wrong fan-out directories, a link, or anything that is not a regular file is skipped without being followed.
  The rebuild returns each path it skipped with its reason, for the command to print.
- In a private store, the rebuild's new catalog has mode 0600, the mode that [ADR 0073](0073-store-permissions-temporaries-and-modes.md) proposes for a private store's catalog.
- The rebuild refuses a link, or anything else that is not a regular file, at `catalog.sqlite` with `store.unusable` before any work, and leaves it for the user to remove.
  The store follows no link below its root and works only on regular files that it has checked ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), so the swap would refuse that name anyway, and refusing it first spares hashing every blob for nothing.
- The rebuild moves its new catalog into place by the four steps of [ADR 0037](0037-store-and-catalog-consistency.md).
  It builds the new catalog under `tmp/`, closes and syncs it, and merges the old catalog's log into the old catalog's own file.
  It then removes the old catalog's `-wal`, `-shm`, and `-journal` files, syncs the root, renames the new file over `catalog.sqlite`, and syncs the root again.
  The first sync of the root makes the removals durable before the new catalog takes the name, and the second makes the rename durable.
  A crash then leaves the old catalog, with every transaction that it committed, or the new one, but for the residual case below.
- The old catalog's log is a `catalog.sqlite-wal` file that holds bytes, or a `catalog.sqlite-journal` file whose first byte is not zero, which SQLite would treat as hot; a journal whose first byte is zero is not a log.
  When a log is there, the rebuild opens the old catalog through the checked open of [ADR 0074](0074-catalog-checked-open-and-connection.md), which reads it, and closes it.
  SQLite plays a hot journal back at the open's first read and applies a write-ahead log at the close, and removes each.
  A log that still holds transactions after the close stops the rebuild with `store.locked` before anything is removed, since another process may have the catalog open.
  The `-journal` file is removed with the other side files, since SQLite would play a hot journal that it found beside the new catalog into the new catalog.
- The residual case is an old catalog whose log the rebuild cannot merge because the checked open refuses that catalog.
  A catalog refused before SQLite first reads it, such as a private store's catalog that is not the user's own or that others can write, keeps its log.
  So does one whose refused open was not the file's last connection.
  The rebuild does not check the log again after a refusal, so the swap removes it unmerged.
  A kill between that removal and the rename then leaves the old catalog without its last transactions, so that it can hold rows of blobs that a `gc` removed, whose files are gone.
  The store never trusts such a row over its file, but the store checker reports it after a kill in that window.

### Consequences

- Good: a run started during a long `gc` or rebuild waits and then completes, and the user sees why it waited.
- Good: `gc` never removes a blob that a running process holds, since no run is open while `gc` holds the lock, and the grace period still protects a file left by a process that held no lock.
- Good: after any crash, every blob row has its file, but for the residual of the rebuild's swap, so an independent checker can assert it after every kill.
- Good: a rebuilt catalog equals the deleted one in every column but the encodings and the revalidation rows, and the next downloads of those files restore both.
- Good: the selection rule has no input or output of its own, so its tests are fast and repeatable, and the mutation run covers it ([ADR 0083](0083-mutation-testing-and-guards-of-the-store.md)).
- Bad: `gc` and the rebuild fail while any run is open, so a user on a busy shared store must find a quiet moment to run them.
- Bad: a run that waits has no bound, so a `gc` that never ends holds every run until the user cancels one.
- Bad: a kept partial download, and a blob that no snapshot references, hold their disk until the user runs `gc`, since `gc` runs only when asked.
- Bad: a rebuilt catalog has lost the encodings and the revalidation rows, so the next run downloads again the files for which it would have sent an ETag.
- Neutral: `synchronous=NORMAL` can lose the last transactions of the catalog after a power loss, which costs at most a rebuild or a download, since the catalog is never trusted over the files.
- Risk: on NFS, Linux emulates `flock` with byte-range locks, and depending on the mount other clients may not see the lock, so `gc` on one machine may not exclude a run on another.
  The grace period still protects recent files, and a rebuild repairs the index.
- Risk: a crafted or damaged catalog can only be removed or rebuilt by the user's own command, so a store with a damaged catalog fails every run until the user acts.
- Risk: an old catalog whose log the rebuild cannot merge, because the checked open refuses it, loses its log at the swap.
  A kill between the removal of its side files and the rename can then leave it with rows whose files are gone; the store never trusts them, and the store checker reports them.

### Confirmation

- The store milestone's tests check these rules, those proposed for approval among them.
- `tests/unit/store/test_lock.py` and `tests/unit/store/test_gc.py` check the lock and the selection, and `tests/unit/store/test_maintenance_gc.py` and `tests/unit/store/test_maintenance_rebuild.py` check the removals and the rebuild.
  `tests/unit/store/test_gc.py` builds its listings in memory and opens no file.
  The store checker in `tests/storecheck/` reads the store after each of the maintenance tests' operations.
- `tests/unit/store/test_lock.py` checks that runs share the lock while `gc` fails at once, that the lock's file is created with the catalog's mode and opened for reading and writing, and that a link at it is refused.
  With a run holding the store open, `tests/unit/store/test_maintenance_gc.py` checks that `gc` fails with `store.locked`, and every blob of the run is still there, and `tests/unit/store/test_maintenance_rebuild.py` that the rebuild fails the same way and builds nothing.
- `tests/unit/store/test_lock.py` and `tests/unit/store/test_store.py` check that with `gc` holding the lock, a run reports its wait once, tries again every 50 milliseconds through the fake clock, and proceeds when `gc` lets go, and that a cancellation ends the wait.
  `tests/fault/test_store_processes.py` checks the same with a run and `gc` in two processes.
- `tests/unit/store/test_gc.py` and `tests/unit/store/test_maintenance_gc.py` check what `gc` removes with no run.
  A blob that no snapshot references and that is older than the grace period goes, a referenced one stays, one newer than the grace period stays, an old temporary file goes, and a journal stays.
  `tests/unit/store/test_maintenance_gc.py` checks that a blob's rows go before its file, that odd entries stay, and that no link is followed.
- `tests/unit/store/test_maintenance_gc.py` kills a child process inside the removal of a blob and of a kept partial, and checks that no blob row is left without its file and that the catalog opens.
  `tests/unit/store/test_maintenance_rebuild.py` stops the rebuild's move at each step and finds the old catalog, its log merged, or the new one, and it kills a rebuild after a killed `gc` and finds no row brought back.
- `tests/unit/store/test_maintenance_rebuild.py` checks that a deleted catalog rebuilds equal to the one deleted, in every column but the encodings and the revalidation rows, and that the rebuild skips and reports each kind of odd file.
- `tests/unit/store/test_maintenance_rebuild.py` checks that before the swap, a log beside the old catalog is merged into it, and a log that another process holds stops the rebuild with `store.locked`.
  A journal whose first byte is zero does not stop it, and a hot journal of another database never reaches the new catalog.
  The root is synced before the rename and after it, and a link at `catalog.sqlite` is refused before any blob is read.
  It also checks that a catalog that the checked open refuses is rebuilt, and that the swap removes a log beside it unmerged, the residual case above.
- `tests/unit/store/test_catalog_open.py` checks that a newer `user_version` and a failed `quick_check` are refused, and a missing catalog is created empty.
- `tests/unit/store/test_catalog_busy.py` checks that a second writer that meets a busy catalog waits through the fake clock and succeeds when the first commits, and fails with `store.locked` past 60 seconds.
- Each of the store's numbers is pinned at the one place in the product that holds it: the grace period by `tests/unit/store/test_gc.py`, and the lock's retry by `tests/unit/store/test_lock.py`.
  The catalog's numbers are pinned by `tests/unit/store/test_catalog_open.py`, the draws of a name by `tests/unit/store/test_layout.py`, and the journal's queue by `tests/unit/store/test_journal_file.py`.
- No test kills a rebuild between the removal of a refused old catalog's side files and the rename, the window of the residual case above.
- No test checks yet that `gc` runs only when the user asks, that the command-line interface prints the notice, or that an operation that only reads the store holds its lock shared, since the commands arrive with the engine milestone.
- The store milestone's review shows the tests failing with each control disabled.
  The disabled controls are runs taking no lock, a run failing at once when the lock is held, `gc` ignoring the grace period or leaving `tmp/` alone, and `gc` deleting a file before its row.
  They also include a rebuild that skips some blobs, one that removes the old catalog's log without merging it, and one that removes the old catalog before renaming the new one.

## Pros and Cons of the Options

### Runs Wait, `gc` and the Rebuild Fail at Once, a Pure Selection, and a Rebuild into a New File

The rules above.

- Good, because a long maintenance slows runs and never fails them, while the user's own maintenance never waits without end.
- Good, because no crash leaves a row without its file, but for the residual of the rebuild's swap, and no catalog is replaced without the user's word.
- Bad, because a run's wait has no bound, and maintenance needs a moment with no run open.

### A Run Fails at Once When the Lock Is Held

The plain reading of "a locked store" in [ADR 0013](0013-exit-codes-and-error-model.md).

- Good, because no run ever waits.
- Bad, because a long `gc` or rebuild fails every run started meanwhile, while a busy host only slows a run.

### A Run Waits up to a Time Limit

A run waits for the lock, then fails with `store.locked`.

- Good, because no run waits without end.
- Bad, because a limit long enough for a large rebuild is too long to be useful, and a shorter one fails runs that would have completed.

### Maintenance Also Waits for the Lock

An exclusive request polls until no run holds the lock.

- Good, because the user's maintenance would not fail on a busy store.
- Bad, because runs that overlap can keep the lock shared without a gap, so an exclusive request that polls could wait forever.

### A Run Rebuilds an Unusable Catalog Itself

A run that finds a damaged catalog rebuilds it before going on.

- Good, because the run would not fail.
- Bad, because a run would then delete and replace a file without the user's word, against [ADR 0037](0037-store-and-catalog-consistency.md), and a rebuild needs the exclusive lock that a run does not hold.

### A Rebuild That Stops or Deletes

The rebuild stops at the first file it cannot index, or deletes it.

- Good, because the user would learn of an odd file at once, or the store would be cleaned.
- Bad, because a rebuild that stops leaves no index at all, and one that deletes removes data implicitly, against [ADR 0037](0037-store-and-catalog-consistency.md).

### A Rebuild in Place

The rebuild empties the old catalog and fills it again.

- Good, because it needs no second file.
- Bad, because a crash midway leaves a catalog that holds only part of the store.

## Open Questions and Further Research

- How long do `gc` and the rebuild take on a store of the sizes our users reach, and so how long does a run wait behind them?
  A timing on a store of a million blobs and of a ChEMBL archive would tell us (research priority: medium).
- Should the user be able to override the grace period for one `gc`?
  The command-line interface of the engine milestone names its settings (research priority: low).
- Should a run waiting for the lock repeat its notice, or show how long it has waited?
  A user study of long waits would tell us (research priority: low).
- How do the store lock and WAL mode behave when `$PROVSNAP_HOME` is on NFS, as home directories often are on clusters?
  [ADR 0037](0037-store-and-catalog-consistency.md) asks the same; a test on a real cluster mount, with processes on one machine and on two, would tell us (research priority: high).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Clock` port, through which a run waits.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store error, "a locked store" among them.
- [ADR 0017](0017-lock-in-three-parts.md): the retrieval manifest, whose format it leaves open for the engine milestone to set.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): blobs kept as served, with their content encoding in the catalog.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store lock, the grace period, `gc` only when asked, and the rebuildable catalog.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the host lock, whose wait slows a run and never fails it, and which is separate from the store lock.
- [ADR 0064](0064-politeness-numbers.md): the deadline, which does not count a wait for a host's lock.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the promotion that heals a blob that a rebuild left without a row.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the catalog's mode for each kind of store, which the rebuild's new catalog takes.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the checked open, which the rebuild's new catalog also passes and through which the old catalog's log is merged, and the busy retry.
- [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md): the partial downloads that a run keeps, which `gc` removes past the grace period.
- [ADR 0077](0077-revalidating-stored-files.md): the revalidation rows, which a rebuild leaves out and a removal deletes.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the paths of the store lock, the catalog, and the rebuild's new file.
- [ADR 0079](0079-run-journal-file.md): the journal, which `gc` never removes, and its queue's bound.
- [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md): the mutation run over the selection rule.

## References

1. [flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html).
   The Linux man-pages project.
   Accessed 2026-12-03.
2. [git-gc](https://git-scm.com/docs/git-gc).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
3. [git-fsck](https://git-scm.com/docs/git-fsck).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
4. [`nix-store --gc`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/gc).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-03.
5. [`nix.conf`](https://nix.dev/manual/nix/2.34/command-ref/conf-file).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-03.
6. [Caching](https://docs.astral.sh/uv/concepts/cache/).
   uv documentation, Astral, October 14, 2026.
   Accessed 2026-11-28.
7. [dvc gc](https://doc.dvc.org/command-reference/gc).
   DVC documentation, Iterative, undated.
   Accessed 2026-11-28.
8. [flock(1)](https://man7.org/linux/man-pages/man1/flock.1.html).
   The util-linux project, util-linux 2.42.4, read in the installed copy.
   Accessed 2026-12-03.
9. [Pragma Statements Supported by SQLite](https://www.sqlite.org/pragma.html#pragma_synchronous).
   SQLite, updated 2026-11-18.
   Accessed 2026-11-28.
