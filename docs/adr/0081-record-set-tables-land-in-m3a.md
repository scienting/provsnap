# ADR 0081: Record-Set Tables, the `TableStore` Port, and the Catalog's Table Rows Arrive in M3a, by the Catalog's First Migration

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

The engine milestone, M3a, defines the `TableStore` port with its Parquet implementation, and adds the catalog's rows for record sets and snapshots by the catalog's first migration of `PRAGMA user_version`.
The store milestone, M2b, builds a catalog of blobs, the encodings each blob was served with, partial downloads, and revalidation rows, and tests the migration rule with a synthetic second version.
We chose this because tables arrive with the engine that writes them, and because a migration that the store milestone has already tested lets the engine milestone add its rows without a new rule.
This record transcribes a decision we have made and proposes no new rule.

## Context and Problem Statement

[ADR 0008](0008-pure-core-behind-six-ports.md) puts every effect behind six ports, one of which, `TableStore`, holds "the tables of normalized records".
[ADR 0037](0037-store-and-catalog-consistency.md) has record-set tables sit behind that port, keyed as [ADR 0023](0023-record-set-root-merkle-tree.md) sets out, stored as Parquet sorted by `_id`, and indexed by a catalog that can be rebuilt from `blobs/`, `tables/`, and `snapshots/`.
It keeps the catalog's schema version in `PRAGMA user_version`, and has schema changes migrate by that version.
The review that led to [ADR 0037](0037-store-and-catalog-consistency.md) planned all of this for one storage milestone.

[ADR 0052](0052-milestones-with-local-exit-criteria.md) then split that milestone.
M2b holds the store, the catalog, and the run journal, and M3a holds "the engine, `lock`, `verify`, tables, the CLI skeleton", and the rest of the first lock.
So the review behind [ADR 0037](0037-store-and-catalog-consistency.md) planned the port for the storage milestone, while [ADR 0052](0052-milestones-with-local-exit-criteria.md) puts tables in M3a, after the store milestone.
`src/provsnap/_ports.py` on `dev` holds the two ports that the network edge needs, `Transport` and `Clock`, and says that the other four "arrive with their own milestones".

The catalog's schema is fixed by version.
SQLite describes `user_version` as "an integer that is available to applications to use however they want" ([SQLite pragmas](https://www.sqlite.org/pragma.html#pragma_user_version)), and [ADR 0080](0080-store-lock-gc-and-rebuild.md) refuses a catalog from a newer provsnap.
A row that the store milestone adds for tables before the engine milestone has designed them would fix a shape that no code yet uses.

So the question this record answers is which milestone brings `TableStore` and the catalog's rows for tables and snapshots, and how the catalog grows to hold them.

## Decision Drivers

- No milestone fixes a shape that it does not use and cannot test.
- The catalog's schema changes only by a numbered migration, so that every catalog says which rows it holds.
- The engine milestone can add its rows without inventing a migration rule.
- The six ports of [ADR 0008](0008-pure-core-behind-six-ports.md) stay six, each arriving with the milestone that implements it.
- The store milestone's exit criterion can be checked without tables.

## Prior Art and Market

Formats that grow keep a version number and read the versions before it.

- **SQLite:** `PRAGMA user_version` is free for the application's own use ([SQLite pragmas](https://www.sqlite.org/pragma.html#pragma_user_version)), and SQLite's own file format "has been fully backwards compatible" since version 3.0.0, and "the SQLite developers are committing to supporting those files for decades into the future" ([SQLite file format changes](https://www.sqlite.org/formatchng.html)).
- **Git's index:** Its header holds a version number, and "The current supported versions are 2, 3 and 4" ([`gitformat-index`](https://git-scm.com/docs/gitformat-index)).
- **`uv`:** Each bucket of its cache is versioned, so that several versions of `uv` "can safely read and write to the same cache directory" ([`uv` cache](https://docs.astral.sh/uv/concepts/cache/)).

| Format | Where the version lives | How a new shape arrives |
| --- | --- | --- |
| SQLite database file | The file's header | New features keep old files readable |
| Git's index | A version number in its header | A new numbered version |
| The cache of `uv` | Each bucket's name | A new bucket for a new version |
| Provsnap's catalog | `PRAGMA user_version` | One migration per version step, in one transaction |

The people who care are users whose stores outlive one provsnap version, and who must be able to open an older catalog with a newer provsnap.

## Considered Options

1. The engine milestone defines `TableStore` and adds the table and snapshot rows by the catalog's first migration, and the store milestone tests the migration rule with a synthetic version (chosen).
2. The store milestone defines `TableStore` and the table and snapshot rows now, in the catalog's first schema.
3. The store milestone reserves the table and snapshot rows in the first schema, and the engine milestone adds `TableStore`.

## Decision Outcome

We chose option 1.
The engine milestone writes the first tables and the first snapshots, so it is the first that can design and test their rows.
The store milestone proves the migration rule on a synthetic version, which costs no table design and leaves the engine milestone a tested path for its own rows.
Each port arrives with the milestone that implements it, as `src/provsnap/_ports.py` already says of the ports after the network edge.

### Rules

#### Rules We Have Decided

- The engine milestone, M3a, defines the `TableStore` port with its Parquet implementation.
- The engine milestone adds the catalog's rows for record sets and snapshots by the catalog's first migration of `PRAGMA user_version`.
- The store milestone's catalog, at schema version 1, covers blobs, the encodings each blob was served with, and partial downloads, with the revalidation rows of [ADR 0077](0077-revalidating-stored-files.md).
- The store milestone tests the migration rule with a synthetic second version.

### Consequences

- Good: no row is fixed before the code that writes it, and the table design stays with the milestone that writes tables.
- Good: the migration rule is tested before the first real migration needs it.
- Bad: the engine milestone's first catalog change is a migration, so every store made by the store milestone's code is migrated once.
- Bad: until the engine milestone, `src/provsnap/_ports.py` declares no `TableStore`, so a reader of the ports does not yet find the tables there.
- Neutral: the catalog remains an index that can be rebuilt from the files, so a migration that fails costs at most a rebuild ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- Risk: the engine milestone could find that its rows need a change in the first schema's tables; it would then make that change by the same migration, which this record's test of the rule already covers.

### Confirmation

- The store milestone's tests check the rules that bind it.
  In `tests/unit/store/test_catalog_open.py`, a synthetic second version migrates a version-1 catalog, each step once, keeping its rows, and a version-1 catalog reaches a synthetic third version through the second.
  A catalog from a newer version is refused with `store.catalog_unusable` and never migrated back, and a test pins the exact text of schema version 1, with its tables of blobs, encodings, partial downloads, and revalidation rows.
- No test checks that `src/provsnap/_ports.py` declares no `TableStore` before the engine milestone; the review of the store milestone's batch does.
- The engine milestone's specification and its records design `TableStore`, its tables under `tables/`, and its migration.

## Pros and Cons of the Options

### Tables and Their Rows in M3a, the Migration Rule Tested in M2b

The rules above.

- Good, because each shape is designed by the milestone that uses it.
- Good, because the migration rule is tested early, on a version that no user ever has.
- Bad, because every early store is migrated once.

### The `TableStore` Port and the Table Rows in M2b

The store milestone would define the port and its rows now.

- Good, because the catalog's first schema would be complete, and no migration would follow soon after.
- Bad, because no code in the store milestone writes a table, so the port and its rows would be designed without a use and tested without one.

### The Table Rows Reserved in M2b, `TableStore` in M3a

The first schema would hold empty tables for record sets and snapshots, and the engine milestone would fill them.

- Good, because the engine milestone would need no migration for its first rows.
- Bad, because the reserved shape would be guessed before the engine's design, and a wrong guess would need a migration anyway.

## Open Questions and Further Research

- What rows does the engine milestone need for record sets and snapshots, and how does a rebuild restore them from `tables/` and `snapshots/`?
  The engine milestone's specification decides, under the rule of [ADR 0037](0037-store-and-catalog-consistency.md) that the catalog can be rebuilt from the files (research priority: medium).
- How long does a migration take on a large catalog, and should it report progress?
  A timing on a catalog of a million blob rows would tell us (research priority: low).

## Related Decisions

- [ADR 0008](0008-pure-core-behind-six-ports.md): the six ports, `TableStore` among them.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set digest that keys a table.
- [ADR 0037](0037-store-and-catalog-consistency.md): tables behind `TableStore`, and migrations by `PRAGMA user_version`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the milestones, with tables in M3a.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog's open, which runs each migration step in one transaction.
- [ADR 0077](0077-revalidating-stored-files.md): the revalidation rows of the first schema.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the `tables/` directory in the store's layout.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the refusal of a newer catalog, and the rebuild.

## References

1. [Pragma Statements Supported by SQLite](https://www.sqlite.org/pragma.html#pragma_user_version).
   SQLite, updated 2026-11-18.
   Accessed 2026-11-28.
2. [File Format Changes in SQLite](https://www.sqlite.org/formatchng.html).
   SQLite.
   Accessed 2026-11-28.
3. [gitformat-index](https://git-scm.com/docs/gitformat-index).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
4. [Caching](https://docs.astral.sh/uv/concepts/cache/).
   uv documentation, Astral, October 14, 2026.
   Accessed 2026-11-28.
