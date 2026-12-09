# ADR 0074: The Catalog Is Created and Checked by the Store's Own Open, Hardened Before Any Row Is Read, and Used Through One Connection Per Open Store

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

Before SQLite ever opens `catalog.sqlite`, the store creates the file itself, exclusively and with its mode, without following a link, and it checks the file again before and after each connection.
The connection turns on SQLite's defensive mode and turns `trusted_schema` off before it reads a row, and the catalog enters WAL mode only after its schema has passed its check.
The catalog needs SQLite 3.31.0 or later, refuses an older one by name, and expresses its schema's rules as `CHECK` constraints rather than `STRICT` tables.
Each open store has one connection, behind its own limiter of one.
We chose these rules because SQLite opens a database by its path and follows a link there, and because another member of a shared store could put a crafted database in place of the catalog.
We also want the system Python of an Enterprise Linux 9 cluster to open a catalog, and the system SQLite of Rocky Linux 9 is 3.34.1.
Parts of this record are proposed and not yet approved, and we approve or change them with the store milestone's batch of records.
They are the further hardening, the schema check, the order of the open, how a busy database is retried, and how transactions run.
They also cover the routing of a partial file's catalog write from its download's thread to the event loop, the constraints' form, how inserts meet an existing row, and what a catalog file must be.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) makes the catalog an SQLite index that can be rebuilt from the files and is never trusted over them, in WAL mode, through one connection per process behind a capacity limiter of one, with its schema version in `PRAGMA user_version`.
[ADR 0009](0009-anyio-for-concurrency.md) runs SQLite in worker threads, each call short or polling for cancellation, and has SQLite queries poll through a progress handler.

The threat model that we approved names the catalog's threat: its rows point at missing or wrong files, or the file is replaced with a crafted database.
That leads to wrong decisions on reuse, and it puts a hostile schema on provsnap's own connection.
Its control, which we approved, has the connection use defensive mode and `trusted_schema` off ([ADR 0073](0073-store-permissions-temporaries-and-modes.md) covers the store's half).
SQLite's own guidance agrees.
It recommends running "PRAGMA trusted_schema=OFF" on each connection "as soon as it is opened", and disabling triggers and views where an application does not use them ([Defense Against the Dark Arts](https://www.sqlite.org/security.html)).
As a further layer, it suggests running `PRAGMA quick_check` "as the first SQL statement after opening the database files", and refusing "any database file containing errors".
Defensive mode disables "language features that allow ordinary SQL to deliberately corrupt the database file" ([SQLite database connection configuration options](https://www.sqlite.org/c3ref/c_dbconfig_defensive.html)).
With `trusted_schema` off, SQLite prohibits "the use of SQL functions inside triggers, views, CHECK constraints" and similar places unless they are tagged innocuous.

Our probes, on Linux with the locked interpreters, which link SQLite 3.54.1, found what those settings leave open.
A crafted trigger that inserts a row still fires with `trusted_schema` off, while with triggers turned off it does not, and with views turned off reading a crafted view fails.
SQLite follows a link at `catalog.sqlite` and writes the link's target, while it refuses a link at its `-wal`, `-shm`, and `-journal` names; a `nofollow` parameter in the database's URI changed nothing.
Under a `umask` of 022, SQLite creates the catalog and its side files with mode 0644, while a catalog first created empty with mode 0600 keeps that mode, and its side files take it.
`PRAGMA journal_mode=WAL` writes the file's header, so a crafted file that a later check refuses would already have been changed.

The version matters too.
SQLite added the defensive setting in 3.26.0 ([release 3.26.0](https://www.sqlite.org/releaselog/3_26_0.html)), the setting that disables views in 3.30.0 ([release 3.30.0](https://www.sqlite.org/releaselog/3_30_0.html)), and the `trusted_schema` setting in 3.31.0, released on 2020-01-22 ([release 3.31.0](https://www.sqlite.org/releaselog/3_31_0.html)).
`STRICT` tables need 3.37.0, and an earlier version that opens a database containing one "will not recognize the keyword and will report an error" ([STRICT tables](https://www.sqlite.org/stricttables.html)).
The base operating system repository of Rocky Linux 9, an Enterprise Linux 9 distribution, holds `sqlite-libs` 3.34.1 and no other version ([Rocky Linux 9 package listing](https://dl.rockylinux.org/pub/rocky/9/BaseOS/x86_64/os/Packages/s/)).
Python added `Connection.setconfig` and `getconfig` in 3.12, and "The availability of these constants varies depending on the version of SQLite Python was compiled with" ([`sqlite3`](https://docs.python.org/3/library/sqlite3.html)).

Concurrency is the last force.
In WAL mode "there can only be one writer at a time", and SQLite warns of "some obscure cases" in which a query on a database in WAL mode returns `SQLITE_BUSY` ([Write-Ahead Logging](https://www.sqlite.org/wal.html)).
SQLite's own busy timeout installs "a busy handler that sleeps", which would block a worker thread without polling ([`sqlite3_busy_timeout`](https://www.sqlite.org/c3ref/busy_timeout.html)).
Our probes found that two connections opening a fresh catalog meet `SQLITE_BUSY` at the journal mode, at the reads, and at the creation.
They also found that in the rollback-journal mode in which a new catalog's schema is created, a `COMMIT` can meet `SQLITE_BUSY` while another connection reads, and that the open race also meets `SQLITE_BUSY_RECOVERY`.
SQLite calls that code an extended error code of `SQLITE_BUSY`, and the primary code is "the least significant 8 bits of the extended result code" ([SQLite result codes](https://www.sqlite.org/rescode.html)).
A default Python connection used from another thread raises `ProgrammingError`, and `check_same_thread=False` lets several threads use it, with writes "serialized by the user" ([`sqlite3`](https://docs.python.org/3/library/sqlite3.html)).

So the question this record answers is how the store opens, hardens, checks, and uses its catalog, so that a crafted or swapped file, a busy database, and an older SQLite cannot harm a run or quietly damage the index.

## Decision Drivers

- A crafted database in place of the catalog cannot run code, cannot be written to, and is refused before provsnap trusts a row of it.
- No link below the store's root is followed, the catalog's included, as far as SQLite lets us control it.
- The catalog's modes are the store's ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), whatever the `umask`.
- A user on Enterprise Linux 9, with the system's SQLite, can open a catalog.
- Every call into SQLite is short or polls for cancellation, and no wait sleeps inside a worker thread.
- Runs that open and write one catalog at once succeed or wait; none fails because of timing.
- A row is checked when it is written and when it is read, and no faulty row is skipped silently.

## Prior Art and Market

SQLite's documentation is the main prior art, since it states what an application that opens an untrusted database file should do; the catalog follows it and goes further where our probes showed a gap.

| SQLite's guidance | The catalog |
| --- | --- |
| Turn `trusted_schema` off on each connection as soon as it is opened | Off before any row is read, and read back |
| Consider disabling triggers and views if the application does not use them | Both off, with extension loading |
| Set the defensive flag, which "prevents ordinary SQL statements from deliberately corrupting the database file" | On, and read back |
| Run `quick_check` or `integrity_check` first, and refuse a file with errors | `quick_check` at every open, then a check of the schema against its version |
| "WAL does not work over a network filesystem" | WAL mode, with the risk on network filesystems recorded in [ADR 0037](0037-store-and-catalog-consistency.md) |

The `trusted_schema` pragma's own page says that "all applications are encouraged to switch this setting off on every database connection as soon as that connection is opened" ([pragma statements](https://www.sqlite.org/pragma.html#pragma_trusted_schema)).

Nix, whose store [ADR 0037](0037-store-and-catalog-consistency.md) compares with ours, has a setting `use-sqlite-wal`, "Whether SQLite should use WAL mode", on by default ([`nix.conf`](https://nix.dev/manual/nix/stable/command-ref/conf-file)).

On types, SQLite converts a value to a column's affinity before a constraint sees it ([SQLite's data types](https://www.sqlite.org/datatype3.html)).
"When text data is inserted into a NUMERIC column, the storage class of the text is converted to INTEGER or REAL", and an INTEGER column "behaves the same as a column with NUMERIC affinity".
A column with no declared type has affinity BLOB, where "no attempt is made to coerce data".
On conflicts, `INSERT OR IGNORE` "skips the one row that contains the constraint violation and continues processing subsequent rows of the SQL statement as if nothing went wrong" ([ON CONFLICT clause](https://www.sqlite.org/lang_conflict.html)), while UPSERT, added in 3.24.0 ([release 3.24.0](https://www.sqlite.org/releaselog/3_24_0.html)), acts "only for uniqueness constraints" and "does not intervene for failed NOT NULL, CHECK, or foreign key constraints" ([UPSERT](https://www.sqlite.org/lang_upsert.html)).
Of the schema table's names, `sqlite_master` "works anywhere" ([the schema table](https://www.sqlite.org/schematab.html)).

The people who care are cluster users, whose stores may be shared and whose system SQLite may be older, and everyone who runs several provsnap processes on one store at once.

## Considered Options

1. The store's own checked open around SQLite's, with hardening, a schema check, WAL after it, `CHECK` constraints at a floor of 3.31.0, busy statements retried through the clock, and one connection per open store (chosen).
2. SQLite's default open by path, with only the two settings that the control names.
3. `STRICT` tables, with a floor of 3.37.0.
4. SQLite's own busy timeout instead of the store's retry.
5. One connection per process for each store, shared by every open of that store in the process.

## Decision Outcome

We chose option 1.
Creating and checking the catalog through the store's own open, which follows no link, keeps SQLite from creating the file through a planted link or with the mode that the `umask` leaves.
Comparing the file after the connection catches a swap that persists.
Hardening before any row is read, and checking the schema before WAL is set, means a crafted file is refused before anything in it runs and before anything is written to it.
The floor of 3.31.0 is the release that added the `trusted_schema` setting that the control requires, and `CHECK` constraints give the schema's rules on that floor, so a cluster's system SQLite can open a catalog.
Retrying a busy statement through the clock port keeps every call short and open to cancellation, and keeping each transaction inside one call keeps the connection's single limiter meaningful.
One connection per open store is the rule of ADR 0037 for a process that opens one store, and a second open of the same store simply contends like a second process.

### Rules

#### Rules We Have Decided

- The catalog's connection runs with SQLite's defensive mode on and `trusted_schema` off, set before any row is read.
- If `catalog.sqlite` is missing, the store creates it exclusively, with its mode ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), without following a link, before SQLite first opens it; a missing catalog is created empty ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- Before each connection, the store opens the file without following a link, checks it, and keeps its device and file serial numbers.
  After the connection, it compares them with those of the path, and a difference refuses the catalog with `store.unusable`, exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- WAL mode is set only after the schema has passed its check, so a file that the check refuses is never written to.
- A rebuild's new catalog is created and checked by the same rules.
- In a store declared shared, another user could still swap the file between the store's checks and SQLite's own open by path, so that provsnap's connection reads or writes another SQLite file that user can reach.
  We accept this as a residual risk, which a private store does not have.
- The catalog needs SQLite 3.31.0 or later: before it opens anything, the store compares the linked SQLite's version with the floor and refuses a lower one with `store.catalog_unusable`, naming the version found.
- The schema expresses its rules as `CHECK` constraints, not as `STRICT` tables.
- Each open store has one `sqlite3` connection, used from worker threads one call at a time behind that store's own capacity limiter of one.
  This is how we read the rule of [ADR 0037](0037-store-and-catalog-consistency.md), "one connection per process", for a process that opens one store; two opens of one store contend as two processes do.
- A catalog that fails `quick_check`, whose schema is not its version's, or whose version is newer than provsnap's is refused with `store.catalog_unusable`, and rebuilding it is the user's explicit operation ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- The catalog runs with `synchronous=NORMAL`, and a busy statement is retried every 50 milliseconds for up to 60 seconds, then fails with `store.locked` ([ADR 0080](0080-store-lock-gc-and-rebuild.md) lists the store's numbers).
  A progress handler, called every 10,000 steps of SQLite's virtual machine, ends a statement when the run has been canceled.

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **Further hardening.**
  Besides defensive mode and `trusted_schema`, the connection turns triggers, views, and extension loading off before it reads a row.
  Each setting is made with `Connection.setconfig` and read back with `getconfig`, and a setting that does not hold, or a setting's constant that this Python lacks, refuses the catalog with `store.catalog_unusable`.
- **The schema check.**
  The schema is read from `sqlite_master` and must equal the expected one for its version, name for name and text for text.
- **The order of the open.**
  After the hardening comes `PRAGMA quick_check`, then the reads of `user_version` and of `sqlite_master`.
  A file whose `sqlite_master` is empty and whose `user_version` is 0 is new, and its schema is created in one transaction that reads both again first; a known older version is migrated in one transaction for each step, each step setting the next `user_version`.
  Then `PRAGMA journal_mode=WAL` is set, and the catalog is refused with `store.catalog_unusable` unless the answer is `wal`.
- **A catalog file.**
  In a private store, `catalog.sqlite` must be a regular file that the user owns and that neither group nor others can write.
  In a store declared shared, it must be a regular file, of any owner, and the write bits of a shared store are accepted.
- **Busy statements.**
  The connection's busy timeout is zero.
  Every statement that meets a busy database, on the open path as on a write, waits through the `Clock` port and tries again, up to the bound above.
  A statement counts as busy when its error's primary result code is `SQLITE_BUSY`, so every extended code of it, such as `SQLITE_BUSY_RECOVERY`, is retried, not only the exact name.
- **Transactions.**
  The connection runs with `autocommit=True`, and each write is one explicit `BEGIN IMMEDIATE` transaction, run from its `BEGIN` to its `COMMIT` within one worker-thread call.
  A transaction that meets a busy database at any statement, its `COMMIT` included, is rolled back within the same call, and the call reports busy; the retry then runs the whole transaction again, its reads included, in a new call.
  No transaction is held open across calls.
- **One path for every write.**
  Every write to the catalog goes through the store's one connection and its limiter, the write that stores a partial file's new head when its download starts over included ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
  A download calls its sink in a worker thread of its own, so a sink method that writes a catalog row reaches the catalog through `anyio.from_thread.run`, with a zero-argument callable ([ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md)).
  That runs the write on the event loop as an ordinary catalog call, behind the limiter and with the busy retry above, while the sink's thread waits for it.
  The head is then stored before the first body byte, a cancellation of the run reaches the wait at once, and a download's worker thread never uses the connection directly.
- **Constraints.**
  `CHECK` constraints test each column's type and form with SQLite's built-in functions, and a column whose type a constraint tests is declared with no type, so that SQLite converts nothing before the check sees it.
  A row that still breaks its rules when read is treated as damaged: it is ignored, and the next write for its key replaces it.
  A write that a constraint refuses is a defect in provsnap, raised as a plain `InternalError`, exit 1, never as an integrity error.
- **Inserts.**
  A blob's row and an encoding are inserted with `ON CONFLICT (<key>) DO NOTHING`, which leaves the row of an existing key as it is and still refuses a row that breaks a constraint.
  A blob row that disagrees with the blob being added is deleted first, in the same transaction ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)), so the row that such an insert leaves in place is an equal one.
  A partial's row and a request's revalidation row replace the older row of their key, with `ON CONFLICT (<key>) DO UPDATE`, which refuses a row that breaks a constraint in the same way.
  No insert uses `INSERT OR IGNORE`.

### Consequences

- Good: a crafted database in place of the catalog is refused before anything in it runs and before anything is written to it, and its triggers and views stay off even if a check were missed.
- Good: SQLite never creates the catalog itself, so the catalog and its side files have the store's modes, and a link planted at its name is refused.
- Good: a system SQLite from 3.31.0 on can open a catalog, so a cluster user needs no SQLite of their own.
- Good: two runs that open or write one catalog at once wait for each other through the clock and never fail by timing, and a cancellation reaches every wait.
- Good: a faulty row is refused when written and ignored when read, never skipped without a word.
- Bad: every open costs a `quick_check`, which reads the whole file; our probe measured 0.32 seconds for a catalog of 2,000,000 rows.
- Bad: `CHECK` constraints are longer to write and to read than `STRICT` column types, and the schema's exact text is pinned by a test, so every change to it is a migration.
- Bad: the store holds more of its own code around SQLite: the checked open, the retry, and the rollback of a busy transaction.
- Risk: in a shared store, the swap between the checks and SQLite's open remains; the check after the connection catches a swap that persists, but not one that is undone in time.
- Risk: a Python built against an SQLite that lacks one of the settings refuses the catalog; the error names the cause, and the user documentation will state the floor.

### Confirmation

The store milestone's tests in `tests/unit/store/` check these rules, those proposed for approval among them.
`tests/unit/store/test_catalog_open.py` checks the open, `tests/unit/store/test_catalog_rows.py` the rows, `tests/unit/store/test_catalog_busy.py` the busy database and the calls, and `tests/unit/store/test_catalog_rebuild.py` a rebuild's new catalog.

- `tests/unit/store/test_maintenance_rebuild.py` checks that a deleted catalog rebuilds equal to the one deleted, apart from the rows that a rebuild leaves out.
  `tests/unit/store/test_catalog_rows.py` checks that a row with a malformed digest, or one that breaks its rules in any other way, is ignored when read and replaced by the next write for its key.
  `tests/contract/test_blob_store.py` checks that a row whose file is missing is not trusted.
- `tests/unit/store/test_catalog_open.py` checks that a catalog replaced by a crafted database is refused, and its header still names the rollback journal, since WAL was never set.
  On the connection that the open hardened, kept after the open refused the crafted file, a crafted trigger does not run, a crafted view cannot be read, and defensive mode keeps `sqlite_master` from being edited.
  A crafted `CHECK` that calls an application function is refused as unsafe.
- `tests/unit/store/test_catalog_open.py` checks that the hardening turns defensive mode on and `trusted_schema`, triggers, views, and extension loading off, and loads no extension.
  It also checks that a setting that does not hold, a setting's constant that this Python lacks, and one that the linked SQLite refuses each refuse the catalog.
- `tests/unit/store/test_catalog_open.py` checks that a missing catalog is created empty with the store's mode, and that a link planted at `catalog.sqlite` is refused and its target is unchanged.
  It checks that a directory or a FIFO in its place is refused, and that a private store refuses a catalog that others can write while a shared store accepts its group's write bit.
  A scripted disk around the system's calls that replaces the file between its check and the connection makes the comparison after the connection refuse it.
- `tests/unit/store/test_catalog_open.py` checks that a faked SQLite version of 3.30.0 is refused with `store.catalog_unusable`, naming it, and that 3.31.0 is accepted.
- `tests/unit/store/test_catalog_open.py` pins the schema's exact text, of `CHECK` constraints and no `STRICT` table, with `synchronous` at `NORMAL` and a busy timeout of zero.
  It checks that a file that fails `quick_check`, a schema other than its version's, and a version newer than provsnap's are refused with `store.catalog_unusable`.
  It also checks that an empty file is a new catalog, and that a known older version migrates one step at a time.
- `tests/unit/store/test_catalog_busy.py` checks that two connections that open a fresh catalog at once, one held busy until a fake clock releases it, both open, the schema is created once, and the mode is `wal`.
  Two processes that open a fresh catalog at once both open as well.
  It also checks that a faked `SQLITE_BUSY_RECOVERY` is retried like `SQLITE_BUSY` at the open and at a write, that an error of another primary code is not retried, and that a catalog that does not answer `wal` is refused.
- `tests/unit/store/test_catalog_busy.py` checks that a creation whose `COMMIT` meets a busy database is rolled back with no table left and no transaction open after its call, and succeeds when run again.
- `tests/unit/store/test_catalog_busy.py` checks that calls run one at a time behind the catalog's own limiter, and that writes made from worker threads reach the catalog through the event loop as ordinary calls.
  `tests/unit/store/test_blobs_partials.py` checks that two downloads that start over at once store their heads through the one connection, one call at a time, each before its download's first body byte.
- `tests/unit/store/test_catalog_rows.py` checks that a record built without its own checks meets the constraint and raises a plain `InternalError` that carries no SQLite exception.
  It also checks that an insert that meets an equal row does nothing and still refuses a row that breaks a rule, and that a blob row that disagrees with the blob being added is replaced.
  It checks that a partial's row and a revalidation row replace the older row of their key, though no test sends a row that breaks a constraint through those two upserts.
- `tests/unit/store/test_catalog_busy.py` checks that a second writer that meets a busy database waits through the fake clock, succeeds when the first commits, and fails with `store.locked` past 60 seconds.
- `tests/unit/store/test_catalog_busy.py` checks that a statement run in steps that the test releases one at a time is ended by a cancellation, with no duration measured.
- `tests/unit/store/test_catalog_rebuild.py` checks that a rebuild's new catalog is drawn in `tmp/` with the catalog's mode, that the floor is checked before its name is drawn, and that it is refused when its file is replaced or removed after its connection closes.
- No test checks the residual risk that this record accepts in a shared store, a swap between the store's checks and SQLite's own open by path.

The milestone's review package shows these tests failing with each control disabled.
Among the disabled controls are defensive mode off, `trusted_schema` on, triggers on, the catalog opened by path with no check, the comparison after the connection removed, and WAL set before the schema check.
The others are the version check removed, the open path without its retry, a busy transaction left open, rollback-journal mode, and no capacity limiter.

## Pros and Cons of the Options

### The Store's Own Checked Open, Hardening, and One Connection Per Open Store

The rules above.

- Good, because a crafted or swapped file is refused before it can act, and a link at the catalog's name is never followed when the store creates it.
- Good, because the floor admits a cluster's system SQLite.
- Good, because every wait can be canceled and no transaction outlives a call.
- Bad, because the store carries more code around SQLite than a plain open.
- Neutral, because the race in a shared store between the checks and SQLite's open remains, as a recorded risk.

### SQLite's Default Open, with the Two Settings Alone

Open the catalog by its path with `sqlite3.connect` and set defensive mode and `trusted_schema` off, as the control's words name.

- Good, because it is the least code, and it meets the control as written.
- Bad, because SQLite follows a link at the catalog's name and creates the file with the mode that the `umask` leaves, as our probes showed.
- Bad, because a crafted trigger still fires with `trusted_schema` off alone, and setting WAL before any check writes to a file that is then refused.

### `STRICT` Tables, with a Floor of 3.37.0

Declare each table `STRICT`, so that SQLite enforces column types itself.

- Good, because the schema would be shorter and its types enforced by SQLite.
- Bad, because the system SQLite of Rocky Linux 9 is 3.34.1, so users of its system Python could not open a catalog.

### SQLite's Busy Timeout

Set a busy timeout and let SQLite wait for a busy database itself.

- Good, because SQLite would handle the waiting, with no retry code of ours.
- Bad, because its handler sleeps inside the call, in a worker thread that then cannot poll for cancellation, against [ADR 0009](0009-anyio-for-concurrency.md).
- Bad, because its waits would not pass through the `Clock` port, so a test could not drive them with a fake clock.

### One Connection Per Process for Each Store, Shared by Its Opens

Keep the words of ADR 0037 literally: one connection per store per process, shared by every open of that store in the process, behind a lock taken inside the worker thread.

- Good, because it keeps the words of [ADR 0037](0037-store-and-catalog-consistency.md) for a process that opens one store twice.
- Bad, because the opens of one store in one process may run on different event loops.
  They would need a lock of their own, taken inside the worker thread, and a registry of open stores keyed by device and file serial number.
- Neutral, because a process that opens one store once, the common case, behaves the same either way.

## Open Questions and Further Research

- Could the catalog be opened without following a link, which would close the residual race in a shared store?
  SQLite's C interface has a flag, `SQLITE_OPEN_NOFOLLOW`, for which "The database filename is not allowed to contain a symbolic link" ([opening a database](https://www.sqlite.org/c3ref/open.html)).
  A `nofollow` parameter in the database's URI changed nothing in our probes, and the flag would also refuse links in the user's own path to the root, which the store accepts (research priority: medium).
- Does the system Python of an Enterprise Linux 9 machine link that system's SQLite, with every setting that the catalog needs?
  We know the SQLite version from the package listing of Rocky Linux 9, not from Red Hat's own, which needs a subscription, and not from the Python build; a run on such a machine would tell (research priority: medium).
- How long does `quick_check` take on the largest catalogs that users will build, and should it run on every open?
  Our probe of 2,000,000 rows took 0.32 seconds, and a measurement on a catalog of a full PubChem bulk run would tell whether that holds (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Clock` port, through which a busy statement waits.
- [ADR 0009](0009-anyio-for-concurrency.md): SQLite in worker threads, each call short or polling, and the progress handler.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store error, and exit 1 for a defect in provsnap.
- [ADR 0037](0037-store-and-catalog-consistency.md): the catalog as an index, WAL mode, and one connection per process.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the zero-argument callable through which a sink's write reaches the event loop.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the insert that two promotions of one digest both reach, and the blob row that a promotion corrects.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the store's half of the same control, and the catalog's modes.
- [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md): the partial file's head, which a start-over writes to the catalog.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the rebuild, a catalog that cannot be used, and the store's numbers.

## References

1. [Defense Against the Dark Arts](https://www.sqlite.org/security.html).
   SQLite, updated 2026-07-10.
   Accessed 2026-12-03.
2. [Database Connection Configuration Options](https://www.sqlite.org/c3ref/c_dbconfig_defensive.html).
   SQLite C interface.
   Accessed 2026-12-03.
3. [Release 3.26.0](https://www.sqlite.org/releaselog/3_26_0.html).
   SQLite, 2018-12-01.
   Accessed 2026-12-03.
4. [Release 3.30.0](https://www.sqlite.org/releaselog/3_30_0.html).
   SQLite, 2019-10-04.
   Accessed 2026-12-03.
5. [Release 3.31.0](https://www.sqlite.org/releaselog/3_31_0.html).
   SQLite, 2020-01-22.
   Accessed 2026-12-03.
6. [STRICT Tables](https://www.sqlite.org/stricttables.html).
   SQLite, updated 2025-06-12.
   Accessed 2026-12-03.
7. [Index of /pub/rocky/9/BaseOS/x86_64/os/Packages/s/](https://dl.rockylinux.org/pub/rocky/9/BaseOS/x86_64/os/Packages/s/).
   Rocky Linux, listing with `sqlite-libs-3.34.1-11.el9_8` and `sqlite-libs-3.34.1-12.el9_9`.
   Accessed 2026-12-03.
8. [sqlite3: DB-API 2.0 Interface for SQLite Databases](https://docs.python.org/3/library/sqlite3.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-12-03.
9. [Write-Ahead Logging](https://www.sqlite.org/wal.html).
   SQLite, updated 2026-08-25.
   Accessed 2026-12-03.
10. [Set a Busy Timeout](https://www.sqlite.org/c3ref/busy_timeout.html).
    SQLite C interface.
    Accessed 2026-12-03.
11. [Result and Error Codes](https://www.sqlite.org/rescode.html).
    SQLite, updated 2026-11-26.
    Accessed 2026-12-03.
12. [Pragma Statements Supported by SQLite](https://www.sqlite.org/pragma.html#pragma_trusted_schema).
    SQLite.
    Accessed 2026-12-03.
13. [Configuration File](https://nix.dev/manual/nix/stable/command-ref/conf-file), setting `use-sqlite-wal`.
    NixOS project, Nix 2.34.9 Reference Manual.
    Accessed 2026-12-03.
14. [Datatypes in SQLite](https://www.sqlite.org/datatype3.html).
    SQLite.
    Accessed 2026-12-03.
15. [The ON CONFLICT Clause](https://www.sqlite.org/lang_conflict.html).
    SQLite, updated 2025-11-22.
    Accessed 2026-12-03.
16. [Release 3.24.0](https://www.sqlite.org/releaselog/3_24_0.html).
    SQLite, 2018-06-04.
    Accessed 2026-12-03.
17. [UPSERT](https://www.sqlite.org/lang_upsert.html).
    SQLite.
    Accessed 2026-12-03.
18. [The Schema Table](https://www.sqlite.org/schematab.html).
    SQLite.
    Accessed 2026-12-03.
19. [Opening a New Database Connection](https://www.sqlite.org/c3ref/open.html).
    SQLite C interface.
    Accessed 2026-12-03.
