# ADR 0087: The Catalog's Version 2 Adds Record-Set and Snapshot Rows That a Rebuild Restores from the Files, and `gc` Reads Its Referenced Set from the Retrieval Manifests Under the Lock

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

The catalog's second schema version, reached by its first migration, adds a row for each stored record-set table, a row for each snapshot, and a row for each record set that a snapshot names.
Each row is written only after its file is durable.
The rebuild restores these rows from `tables/` and `snapshots/`, giving a row only to a table that verifies against its digest and to a `snapshot.lock` that the strict reader accepts.
`gc` reads the set of blobs that snapshots reference from the retrieval manifests under `snapshots/`, never from the catalog's rows.
It reads that set only once it holds the store lock exclusively, so that no `lock` can place a snapshot between the read and the removals, and it removes no table.
We chose this because [ADR 0037](0037-store-and-catalog-consistency.md) never trusts the catalog over the files, and because a referenced set read before the lock could miss a snapshot written meanwhile and delete the blobs that it pins.
That the engine milestone adds these rows by the catalog's first migration, and that the rebuild is an explicit operation under the exclusive lock, transcribe decisions we have made.
The rows, their rebuild, where the referenced set comes from and when it is read, and `gc` leaving tables in place are proposed and not yet approved.
So are `gc` failing with `store.unusable` when a lock or a manifest cannot be read, and the commands `provsnap gc`, with `--grace-days`, and `provsnap store rebuild`, which fail at once with `store.locked` while a run holds the store.
We approve or change them with the engine milestone's batch of records.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) makes the SQLite catalog an index that can be rebuilt from `blobs/`, `tables/`, and `snapshots/`.
Files are written before their rows, a row whose file is missing is never trusted, and the catalog's schema changes by migrations keyed on `PRAGMA user_version`.
[ADR 0081](0081-record-set-tables-land-in-m3a.md) has the engine milestone, M3a, add the catalog's rows for record sets and snapshots by the catalog's first migration.
The store milestone's version 1 covers blobs, their encodings, partial downloads, and revalidation rows, and that milestone tests the migration rule on a synthetic second version.
Its open question asks which rows the engine milestone needs, and how a rebuild restores them from `tables/` and `snapshots/`.

[ADR 0080](0080-store-lock-gc-and-rebuild.md) settles the rest of the catalog's life.
A damaged catalog, or one from a newer provsnap, is refused with `store.catalog_unusable`; a missing one is created empty; and the rebuild is an explicit operation under the exclusive store lock, whose command the engine milestone names.
`gc` runs only when asked, holds the lock exclusively, and removes a blob that no snapshot references once it is older than the grace period of 14 days.
Its proposed rules have `gc` take the set of referenced `raw_sha256` values from its caller, and note that observed artifacts are recorded only in the retrieval manifest, whose format the engine milestone sets ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
They also have the rebuild index what is valid, delete nothing, and return each path it skipped with its reason.

Two facts shape the referenced set.
A snapshot's `content` names only its pinned artifacts ([ADR 0017](0017-lock-in-three-parts.md)), while its retrieval manifest lists every blob that its run read, observed responses and the reads that planning needed included.
A referenced set built from `content` alone would therefore let `gc` remove the observed blobs that a snapshot's `verify` checks.
And if the caller of `gc` reads the set before `gc` takes the lock, a `lock` that starts after the read and ends before the lock is taken writes a snapshot whose blobs are missing from the set.
With a grace period of zero days, `gc` then removes them.

So the question this record answers is which rows the catalog's version 2 adds, how they are written and rebuilt, and where and when `gc` reads the set of blobs that it must keep.

## Decision Drivers

- The catalog stays an index of the files, never trusted over them, so a lost catalog costs at most a rebuild ([ADR 0037](0037-store-and-catalog-consistency.md)).
- Every row has its file at every point, as [ADR 0080](0080-store-lock-gc-and-rebuild.md) has it for blobs.
- A rebuilt catalog equals the one it replaces, apart from what the files cannot tell.
- `gc` never removes a blob that a stored snapshot references, observed blobs included.
- No `lock` can place a snapshot between the moment `gc` learns what is referenced and the moment it removes anything.
- A snapshot that `gc` cannot read stops `gc`, rather than shrinking the set of blobs it keeps.
- The catalog gains only the rows that the engine milestone writes and tests.

## Prior Art and Market

Stores that collect garbage take their set of live objects from different places, at different times.

- **Git:** `git prune` "runs `git fsck --unreachable` using all the refs available in `refs/`", and prunes the loose objects that are "unreachable from any of these head objects" ([`git-prune`](https://git-scm.com/docs/git-prune)).
  The live set is computed from the refs on disk when it runs; [ADR 0080](0080-store-lock-gc-and-rebuild.md) records the risk that Git admits when another command runs at the same time.
- **Nix:** `nix-store --gc` deletes "all paths in the Nix store not reachable via file system references from a set of 'roots'", and `--print-live` and `--print-dead` show the two sets ([`nix-store --gc`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/gc)).
  Its database of store paths is checked against the store by `nix-store --verify`, which "verifies the internal consistency of the Nix database, and the consistency between the Nix database and the Nix store", and "Any inconsistencies encountered are automatically repaired" ([`nix-store --verify`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/verify)).
  We read Nix 2.34.9 in the installed copy.
- **Schema versions:** how SQLite's `user_version`, Git's index, and the cache of `uv` version a format that grows is compared in [ADR 0081](0081-record-set-tables-land-in-m3a.md).

| Tool | Where the live set comes from | When it is read | The index beside the files |
| --- | --- | --- | --- |
| Git | The refs under `refs/` | When `git prune` runs, beside other commands | None; the objects and refs are the truth |
| Nix | Roots, followed through the references between paths | During collection | A database that `nix-store --verify` checks and repairs automatically |
| Provsnap | The retrieval manifests under `snapshots/` | After `gc` holds the store lock exclusively | A catalog rebuilt from the files, only when asked |

Provsnap takes its live set from files, as Git and Nix do, and reads it under the lock that keeps every run out, which closes the window that Git leaves open.
The people who care are those who share a store between many runs and run `gc` to reclaim space, and who must never lose a blob that a snapshot still pins or that its `verify` checks.

## Considered Options

1. Version 2 with rows for record sets, snapshots, and the record sets of each snapshot; a rebuild from verified tables and accepted locks; a referenced set read from the manifests under the lock; and no table removed by `gc` (chosen).
2. As option 1, with rows of each snapshot's blobs, from which `gc` reads its referenced set.
3. Rows for record sets only, with rows for snapshots in a later version.
4. A referenced set that the caller of `gc` reads before `gc` takes the lock.
5. `gc` also removes tables that no snapshot names.

## Decision Outcome

We chose option 1.
It gives the catalog the rows for record sets and snapshots that [ADR 0081](0081-record-set-tables-land-in-m3a.md) assigns to the engine milestone, and every one of them can be restored from the files, so a rebuilt catalog equals the original.
Reading the referenced set from the manifests keeps `gc` on the files, which are the truth, and covers the observed blobs that `content` does not name.
Reading it only after the exclusive lock is held means that no run is open, so no snapshot can appear between the read and the removals.
Leaving tables in place keeps this milestone's `gc` to the blobs and temporary files that [ADR 0080](0080-store-lock-gc-and-rebuild.md) names, and the record-set rows stay for a later `gc` that removes tables.

### Rules

#### Rules We Have Decided

- The engine milestone adds the catalog's rows for record sets and snapshots by the catalog's first migration of `PRAGMA user_version` ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).
- The catalog is an index that can be rebuilt from `blobs/`, `tables/`, and `snapshots/`; files are written before their rows, and a row whose file is missing is never trusted ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A damaged catalog, or one from a newer provsnap, is refused with `store.catalog_unusable`, exit 7, and a missing catalog is created empty ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- The rebuild is an explicit operation under the exclusive store lock, and the engine milestone names its command ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- `gc` runs only when the user asks for it, holds the store lock exclusively, and removes a blob that no snapshot references once its file is older than the grace period of 14 days ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The rows of version 2.**
  The catalog's history of schemas gains its second step, the migration from version 1 to version 2, which adds three tables, each with `CHECK` constraints as the tables of version 1 have.
  `record_sets` is keyed by the record-set digest and holds the record set's name, `records`, `root_sha256`, `license_root_sha256`, and `schema_sha256`.
  `snapshots` is keyed by the snapshot ID.
  `snapshot_record_sets` holds a snapshot ID and a record-set digest in each row, one row for each record set that the snapshot names.
  The store milestone's rule for migrations applies unchanged, one step for each version, each in one transaction ([ADR 0074](0074-catalog-checked-open-and-connection.md)).
- **Every row after its file.**
  A run adds a table's record-set row after the table store returns, and the snapshot writer adds a snapshot's rows after the snapshot's files are durable ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
  So every row has its file, as [ADR 0080](0080-store-lock-gc-and-rebuild.md) has it for blobs.
  The table store adds no row and imports no catalog ([ADR 0086](0086-record-set-tables.md)).
- **The rebuild of the new rows.**
  Under the exclusive store lock, the rebuild restores the rows of version 2 from `tables/` and `snapshots/`.
  A table that verifies against the digest it is stored under ([ADR 0086](0086-record-set-tables.md)), through a callable that the rebuild's caller passes, gets its row.
  A `snapshot.lock` that the strict lock reader accepts gets all its rows, those that name a record set whose table got no row included.
  Anything else is skipped and reported, as a blob is ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), and the store's maintenance module imports neither the table store nor the manifest's reader.
- **Where the referenced set comes from.**
  The referenced set of `gc` is the `raw_sha256` of every row of every retrieval manifest under `snapshots/`, read from the files and never from the catalog's rows.
  A `snapshot.lock` or a retrieval manifest that cannot be read makes `gc` fail with `store.unusable`, exit 7, and remove nothing, because a referenced set that missed a snapshot would delete what that snapshot references.
- **When it is read.**
  `gc` takes a callable that returns the referenced set, and calls it only after it holds the store lock exclusively, so that no `lock` can write a snapshot between the read and the removals.
  This narrows the proposed rule of [ADR 0080](0080-store-lock-gc-and-rebuild.md), under which `gc` takes the set itself, to a callable that `gc` calls under the lock; the selection still takes the set that the callable returns.
- **No table is removed.**
  `gc` removes no table, and removing tables is left for a later record; tables keep their record-set rows, so that a later `gc` can read what references them.
- **The commands.**
  The commands are `provsnap gc`, with `--grace-days`, whose default is the grace period of 14 days, and `provsnap store rebuild` ([ADR 0090](0090-command-line-interface-and-python-api.md)).
  Both take the store lock exclusively without waiting, and fail with `store.locked`, exit 7, when a run holds the store, as [ADR 0080](0080-store-lock-gc-and-rebuild.md) proposes.
  The rebuild prints the names it skipped, escaped as every printed string is ([ADR 0090](0090-command-line-interface-and-python-api.md)).

### Consequences

- Good: every row of version 2 can be restored from the files, so a catalog that is deleted after a `lock` rebuilds equal to the original in every column of the new tables.
- Good: `gc` keeps every blob that any stored snapshot's run read, observed responses and planning reads included, so `verify` still finds them.
- Good: a `lock` that runs while `gc` waits to start is either finished and counted, or not yet begun, so `gc` never removes what a new snapshot pins.
- Good: a damaged snapshot stops `gc` with a clear error, rather than letting it remove blobs the snapshot references.
- Bad: `gc` reads every manifest of every snapshot on each run, which takes longer as a store grows.
- Bad: a snapshot whose lock or manifest cannot be read blocks `gc` until the user repairs or removes it.
- Bad: tables are never removed in this milestone, so a store's `tables/` only grows.
- Neutral: the catalog's rows for snapshots are not used by `gc`, so they serve lookups and the rebuild's check, not the safety of removals.
- Risk: two record sets that share a digest share one record-set row, which holds one name ([ADR 0086](0086-record-set-tables.md)); a reader that trusted that name would show the wrong one, which is why the name is informative.

### Confirmation

The engine milestone's tests check these rules, those proposed for approval among them; none of them exists yet on `dev`, and each arrives with the code it tests.

- The catalog's tests check that a catalog of version 1 with blob rows migrates to version 2 and keeps them.
- The maintenance tests check that a catalog deleted after a `lock` rebuilds equal to the original in every column of the new tables, and that a corrupted table and a lock that the reader refuses are skipped and reported by name.
- The maintenance tests check that `gc` with a grace period of zero days, after a `lock`, removes no referenced blob, and removes a blob that no snapshot references.
  They also check, through a fake, that the callable that returns the referenced set runs under the lock, and that `gc` with a damaged manifest removes nothing and exits 7.
- The store's independent checker, `tests/storecheck/`, reads the rows of version 2 when the catalog has them.
  It checks that each `record_sets` row is well formed and has its table's file, and that each `snapshots` row has its `snapshot.lock`.
  It checks that each `snapshot_record_sets` row names a `snapshots` row and holds a well-formed record-set digest.
  That digest need not have a `record_sets` row, since the rebuild restores every row of a snapshot while it gives a table that fails no row.
  Each of these rules has a self-test, accepted and refused.
  The kill tests of the engine milestone rest on it, since a row written before its file is what a kill between the two would leave.
- The command-line contract tests check that `gc` and the rebuild exit 7 while a run holds the store.
- The engine milestone's review shows the tests failing when the referenced set of `gc` ignores the manifests, and when `gc` calls its callable before it takes the lock.

## Pros and Cons of the Options

### Snapshot Rows, a Rebuild from the Files, and a Referenced Set Read Under the Lock

The rules above.

- Good, because every row can be restored from the files, and `gc` trusts only the files.
- Good, because no snapshot can appear between the read of the set and the removals.
- Bad, because `gc` reads every manifest each time it runs.

### Rows of Each Snapshot's Blobs

Add a row for each blob that a snapshot's run read, and have `gc` read its referenced set from those rows.

- Good, because `gc` would read one query instead of every manifest.
- Bad, because `gc` would trust the catalog over the files, against [ADR 0037](0037-store-and-catalog-consistency.md), and a lost or stale row would let it remove a blob that a snapshot pins.

### Rows for Record Sets Only

Add the record-set rows now, and the snapshot rows in a later version.

- Good, because it is less code in this milestone.
- Bad, because [ADR 0081](0081-record-set-tables-land-in-m3a.md) assigns both kinds of rows to the engine milestone, and a later version would need a second migration soon after the first.

### A Referenced Set Read Before the Lock

The caller of `gc` reads the manifests, and `gc` then takes the lock and removes what the set leaves out.

- Good, because `gc` would take a plain set, as [ADR 0080](0080-store-lock-gc-and-rebuild.md) words it.
- Bad, because a `lock` that starts after the read and ends before `gc` takes the lock writes a snapshot whose blobs the set misses, and a grace period of zero days lets `gc` remove them.

### `gc` Also Removes Tables

Remove each table that no stored snapshot names.

- Good, because `tables/` would shrink with the blobs.
- Bad, because [ADR 0080](0080-store-lock-gc-and-rebuild.md) names only blobs and temporary files, and which snapshots name a table, and how a table's grace period is measured, need a record of their own.

## Open Questions and Further Research

- How long does reading every manifest take in a store with thousands of snapshots?
  A timing on a store built by repeated `lock` runs would tell us whether `gc` needs an index that it checks against the files (research priority: medium).
- When, and on what evidence, should `gc` remove tables?
  The record that adds it must say what references a table and how its age is measured (research priority: medium).
- Should a snapshot that `gc` cannot read have a way forward other than the user's repair, such as a command that sets the snapshot aside?
  The first reports of such snapshots would show how often it happens (research priority: low).
- Should `gc` compare the referenced set with the catalog's snapshot rows, and report a disagreement as a sign of a stale catalog?
  It would add a check without changing what `gc` removes (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0017](0017-lock-in-three-parts.md): `content` names only pinned artifacts, and the retrieval manifest lists the rest.
- [ADR 0037](0037-store-and-catalog-consistency.md): the catalog as an index of the files, never trusted over them.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog's open, which runs each migration step in one transaction.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store lock, `gc`, the rebuild, and the grace period.
- [ADR 0081](0081-record-set-tables-land-in-m3a.md): the rows for record sets and snapshots, added by the first migration.
- [ADR 0082](0082-how-writers-build-a-lock.md): the one writer of a snapshot's directory, which adds the snapshot's rows.
- [ADR 0086](0086-record-set-tables.md): the tables and their verification, which the rebuild uses.
- [ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md): the retrieval manifest that `gc` reads, and the snapshot writer.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the commands `gc` and `store rebuild`, and the printer.

## References

1. [git-prune](https://git-scm.com/docs/git-prune).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-07.
2. [`nix-store --gc`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/gc).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-07.
3. [`nix-store --verify`](https://nix.dev/manual/nix/2.34/command-ref/nix-store/verify).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-07.
