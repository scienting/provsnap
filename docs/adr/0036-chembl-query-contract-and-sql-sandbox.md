# ADR 0036: The ChEMBL Query Contract and SQL Sandbox

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

A ChEMBL record set is the result of one SQL statement from the recipe.
For each query, the recipe declares its name, its key columns, the column that gives the publication year, and a type and a role for every output column.
The query runs against the release's SQLite file, opened `immutable` after a `quick_check`, under an authorizer allowlist and SQLite's documented settings for untrusted input.
A step budget and a cap on temporary space bound the query, and a value that does not fit its declared type is a typed error.
We chose this because a read-only connection alone let a query write files in our prototype, and because untyped query output would make record hashes depend on how SQLite happened to store a value.

## Context and Problem Statement

ChEMBL publishes numbered releases.
Its [downloads page](https://chembl.gitbook.io/chembl-interface-documentation/downloads) offers each release as SQLite, MySQL, and PostgreSQL versions of the database, with SDF, FASTA, and release note files, and gives release 37, of May 2026, its own DOI (digital object identifier).
The [release directory](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/) lists `chembl_37_sqlite.tar.gz` at 5.4G (in the listing's binary units; 5,764,252,857 bytes), beside PostgreSQL and MySQL archives of 1.9G and 2.0G and a `checksums.txt` file, which the [release README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/README) describes as "SHA-256 checksum hashes for ftp files".
The same README says the SQLite archive holds the files required to load `chembl_37` data into SQLite version 3.26.0.
Release 37 holds 2,921,148 compounds and 24,527,044 activities, according to its [release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/chembl_37_release_notes.txt).
ChEMBL licenses the data under "a Creative Commons Attribution-Share Alike 3.0 Unported License" ([ChEMBL About page](https://chembl.gitbook.io/chembl-interface-documentation/about)), and the [required attribution](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README) should give the URL of the ChEMBL resource and its release version.

The ChEMBL adapter's record sets are the results of SQL queries that the recipe supplies against such a release.
A lock records each query, so anyone holding the lock can run it again against the same release.
A lock can come from anyone, so the query in it is untrusted input, and so is the database file, whatever its hash.

Our first design relied on opening the database file read-only, and a prototype on SQLite 3.54.1 tested that reliance:

- On a `mode=ro` connection, `ATTACH DATABASE` created a new file, and a `CREATE TABLE … AS SELECT` wrote data into it.
- `VACUUM INTO` wrote a complete copy of the database to another path.
  That copy alone can fill a disk when the database is 30 gigabytes.
- `random()` and `datetime('now')` ran, and an endlessly recursive query stopped only when a progress handler interrupted it.
- Each of those was refused under an authorizer that allows only listed actions, the attached-database limit at 0, defensive mode on, `trusted_schema` off, and `query_only` on, and an ordinary join still ran.

SQLite's documentation explains each result.
The [URI documentation](https://www.sqlite.org/uri.html) says `mode=ro` opens one file read-only, and a [forum thread](https://sqlite.org/forum/info/64974a312359c7f4b1dbdee474e7c866b4da80fa8391812cd5ea7b1227d22d31) on the SQLite site shows that the connection's open flags, not that mode, govern what an attached file may do.
The [option that allows ATTACH to create a new file](https://www.sqlite.org/c3ref/c_dbconfig_defensive.html) has existed since SQLite 3.49.0, and "This ability of ATTACH to create a new database is enabled by default"; the [release history](https://www.sqlite.org/changes.html) says the new options "All default to 'on'".
The [VACUUM documentation](https://www.sqlite.org/lang_vacuum.html) says that with `INTO` "a new database is created in a file named by the argument", and that `VACUUM INTO`, unlike `VACUUM`, is not a write operation on the source.
The [PRAGMA documentation](https://www.sqlite.org/pragma.html) warns that with `query_only` "the database is not truly read-only".

The first design also left the output of a query untyped.
`cursor.description` carries column names and no types.
A `NUMERIC` column returned an `int` for one row and a `float` for the next, and a 20-digit integer came back as `1.2345678901234567e+19`.
That behavior follows from SQLite's [type affinity](https://www.sqlite.org/datatype3.html): "A column with NUMERIC affinity may contain values using all five storage classes", and conversions keep "about 15.95 significant decimal digits".
Nothing said which column gives the `_id`, the publication year, or each role.

Query results also vary with the SQLite version and the query plan.
`sum` over reals depends on the SQLite version: a [reply on the SQLite forum](https://sqlite.org/forum/forumpost/23b8688ef4) explains that Kahan-Babushka-Neumaier summation "was added in version 3.43.0 in order to increase the accuracy of sum() and avg()".
`group_concat` or `LIMIT` without `ORDER BY` depends on the query plan that SQLite chooses; the [aggregate function documentation](https://www.sqlite.org/lang_aggfunc.html) says "The order of the concatenated elements is arbitrary unless an ORDER BY argument is included".
Other functions are non-deterministic by definition: the [deterministic functions page](https://www.sqlite.org/deterministic.html) lists `random()`, `changes()`, `last_insert_rowid()`, and `sqlite3_version()` as non-deterministic, along with date and time functions that use "now", `localtime`, or `utc`.

## Decision Drivers

- A query from a recipe or a lock cannot write a file, attach another database, load code, or run without bound.
- Record hashes depend on the declared types, never on SQLite's storage class for a value.
- The same query on the same release gives the same rows, or the documentation names the constructs that prevent it.
- The recipe keeps a user-written query field, which the scope of 0.1 requires ([ADR 0004](0004-scope-of-0-1.md)).
- The controls run on every platform we support, from Python's standard `sqlite3` module.
- A run can be canceled promptly, even inside a long query ([ADR 0009](0009-anyio-for-concurrency.md)).
- A 30-gigabyte database does not leave more than its own copy on disk.

## Prior Art and Market

ChEMBL serves its data three ways: relational downloads, [web services](https://chembl.gitbook.io/chembl-interface-documentation/web-services/chembl-data-web-services) at `https://www.ebi.ac.uk/chembl/api/data/`, and the official Python client, [`chembl_webresource_client`](https://github.com/chembl/chembl_webresource_client).
The [2015 web services paper](https://pmc.ncbi.nlm.nih.gov/articles/PMC4489243/) describes the services' filtering, ordering, and paging, and notes that a local relational copy lets a user "build an SQL query that will retrieve a specific subset of data from the database".
The web services have a `status` resource that reports the database version they serve.
Their results are still paginated over a live release, and the client [caches responses](https://raw.githubusercontent.com/chembl/chembl_webresource_client/master/chembl_webresource_client/settings.py) for 24 hours by default (`CACHE_EXPIRE = 60 * 60 * 24`), with no record of release, query, or hash in its README.
Researchers who want reproducible ChEMBL subsets today, in our experience, download a release, load it into SQLite or PostgreSQL, and keep their SQL in a script; nothing ties the script's output to the release file by hash.

SQLite's [security guidance](https://www.sqlite.org/security.html) is the reference for this problem.
For "untrusted SQL inputs" it lists defensive mode, reduced limits (with a high-security value of 0 for the attach limit), an authorizer, a progress handler or `sqlite3_interrupt()`, and a hard heap limit.
For database files "of uncertain provenance" it adds turning `trusted_schema` off "on each database connection as soon as it is opened", running `PRAGMA integrity_check` or `PRAGMA quick_check` "as the first SQL statement after opening", and leaving `mmap_size` at 0.
The [authorizer documentation](https://www.sqlite.org/c3ref/set_authorizer.html) names our case as its purpose: "An authorizer is used when preparing SQL statements from an untrusted source", and it is "invoked only during `sqlite3_prepare()` or its variants".
Python's [`sqlite3` module](https://docs.python.org/3/library/sqlite3.html) exposes `set_authorizer`, `set_progress_handler`, `setlimit` (added in 3.11), `setconfig` with `SQLITE_DBCONFIG_DEFENSIVE` and `SQLITE_DBCONFIG_TRUSTED_SCHEMA` (added in 3.12), and URI opening.
Every control except the temporary-space cap, whose mechanism is open, is reachable from Python 3.12 through them.
The module's list of `setconfig` constants does not include the attach-create or attach-write options, so the attach limit is how we stop `ATTACH` from Python.

[Datasette](https://docs.datasette.io/en/stable/sql_queries.html) "treats SQLite database files as read-only and immutable", lets users "run any SELECT query you like", and by [default](https://docs.datasette.io/en/stable/settings.html) gives each query "a time limit of one second" and returns at most 1,000 rows.
Its documentation does not say whether it uses an authorizer, and its goal is publishing a database for browsing, not reproducing a query's result by hash.

DuckDB's [security guide](https://duckdb.org/docs/2.0/operations_manual/securing_duckdb/overview.html) warns "Do not execute SQL from untrusted sources without proper sandboxing", offers `enable_external_access = false` so that "ATTACH cannot attach to a database in a file", caps temporary files with `max_temp_directory_size`, and freezes settings with `lock_configuration`.
It calls these settings "defense-in-depth" that "are not a substitute for proper sandboxing", and recommends a container, a virtual machine, or operating-system sandboxing for untrusted SQL.

The table compares the tools on who writes the SQL, how they confine it, and whether their output is typed and hashed.

| Tool | Who writes the SQL | File and attach controls | Time and resource bounds | Typed, hashed output |
| --- | --- | --- | --- | --- |
| ChEMBL web services | ChEMBL (fixed resources) | Not applicable | Server-side | No; JSON pages over a live release |
| Datasette | Any user, `SELECT` only | Read-only, immutable files | 1-second default time limit; 1,000 rows | No |
| DuckDB with its security settings | Any user | `enable_external_access = false`; locked configuration | Temporary directory cap; memory and thread limits | No |
| A script against a downloaded release | The researcher | None by default | None by default | No |
| provsnap | The recipe author; any lock holder can rerun it | Authorizer allowlist, attach limit 0, defensive mode, `trusted_schema` off, `query_only`, no extensions, `immutable` | Step budget, cancellation poll, temporary-space cap | Yes: declared types and roles, typed errors |

## Considered Options

1. User SQL under a contract: declared output columns, one statement, an authorizer allowlist and SQLite's untrusted-input settings, an immutable file after `quick_check`, and typed results (chosen).
2. Only curated queries with fixed schemas, and no user SQL.
3. Queries in a subprocess, confined by the operating system.
4. A read-only connection alone.

## Decision Outcome

We chose option 1.
It keeps the recipe's query field while closing every write and nondeterminism path the prototype found.
It does so with controls that SQLite documents for this case and that the `sqlite3` module of Python 3.12 reaches where its SQLite build provides them, apart from the temporary-space cap, whose mechanism is open.
Declaring the output columns turns SQLite's per-value storage classes into the recipe's types, so a record hash does not depend on how a value was stored.
Our documentation says which constructs are not deterministic, so it does not let a user believe a lock promises more than SQLite guarantees.

### Rules

- For each query, the recipe declares its name, its key columns, the column that gives the publication year, and a type and a role for every output column.
  The types come from the value mapping of [ADR 0018](0018-canonical-json-and-number-domain.md), and this shape is part of the recipe model.
- A query is one SQL statement.
- It runs under an authorizer that allows `SELECT`, reads of the main database, and a list of deterministic functions, and denies everything else.
- The connection also sets the attached-database limit to 0, turns on defensive mode, and turns off `trusted_schema` and extension loading, with `query_only` on.
- A progress handler enforces a step budget and polls for cancellation ([ADR 0009](0009-anyio-for-concurrency.md)), and temporary space is capped.
- The database file is opened `immutable` after a `quick_check`.
  The file is treated as untrusted input even when its hash matches the lock.
- A returned value that does not fit its declared type is a typed error.
- The lock's `context` records the SQLite version.
- The documentation states that results are `exact` for deterministic queries, and names the constructs that are not deterministic.
- A record's `_public_on` is the publication year of its source document, at `year` precision.

### Consequences

- Good: a hostile query in a recipe or a lock cannot write a file, attach another database, or call a nondeterministic function.
  It runs only within the step budget and the temporary-space cap, whose value and mechanism are still open.
  A bug in SQLite itself is not contained.
- Good: results have the types the recipe declared, so a record hash does not depend on how SQLite stored a value.
- Good: the declared key, year, and role columns tell provsnap which column is `_id`, which gives `_public_on`, and what each column holds, so ChEMBL record sets join the rest of the lock like any other source's.
- Bad: a query that uses one of the named constructs may give different results on another SQLite version or query plan.
- Bad: the archive is large: ChEMBL 37 is 5.76 gigabytes compressed and 30.5 gigabytes unpacked ([ADR 0037](0037-store-and-catalog-consistency.md)).
  The adapter unpacks the database to `tmp/`, runs the queries, and discards the unpacked copy by default.
- Bad: a recipe author must write the column declarations by hand, and an error in them surfaces only when a value does not fit.
- Risk: `immutable` tells SQLite to skip change detection, and the [URI documentation](https://www.sqlite.org/uri.html) warns that a file changed anyway can give incorrect results or `SQLITE_CORRUPT`.
  The file is a copy that provsnap unpacks to `tmp/` for the run and discards; no other process is expected to write it, and nothing hashes it again after unpacking.
- Risk: `quick_check` "does not verify UNIQUE constraints and does not verify that index content matches table content" ([PRAGMA documentation](https://www.sqlite.org/pragma.html)), so a crafted file with inconsistent indexes passes it.
  Defensive mode, `trusted_schema` off, and the authorizer still limit what SQL can do with such a file, but they do not detect an inconsistent index, so that risk remains.

### Confirmation

A hostile-query suite will have one test for each denied action, and will assert that no file appears outside the store.
A typing test will cover a column that mixes integers and reals, and a cancellation test will interrupt a long query.
These tests arrive with the ChEMBL adapter.
The recipe model's own tests check the recipe shape.

## Pros and Cons of the Options

### User SQL Under a Contract

The recipe carries SQL and its declared output, and the adapter runs it under SQLite's documented controls.

- Good, because users keep the full expressiveness of SQL over a ChEMBL release.
- Good, because each control is one SQLite or Python call, and the prototype showed that together they refused every write path it tried while an ordinary join still ran.
- Good, because results are typed and their nondeterministic cases are named.
- Bad, because the controls live in the same process as provsnap, so a bug in SQLite itself is not contained; SQLite's own guide calls its precautions "an extra layer of defense against zero-day exploits", not a sandbox.
- Bad, because we must maintain the allowlist of functions whenever SQLite adds functions.

### Only Curated Queries with Fixed Schemas

Provsnap would ship named queries, such as activities for a target, and recipes would choose among them.

- Good, because no untrusted SQL would ever run, and every schema would be known in advance.
- Bad, because it removes the recipe's query field, which the scope of 0.1 keeps ([ADR 0004](0004-scope-of-0-1.md)).
- Bad, because every new question a researcher asks would need a provsnap release.

### Queries in a Subprocess, Confined by the Operating System

The query would run in a separate process with no write access to the filesystem, under `seccomp`, Landlock, or the macOS sandbox.

- Good, because it is stronger: a bug in SQLite could not write files or reach the network.
- Good, because it is what DuckDB's guide recommends for untrusted SQL.
- Bad, because it is platform-specific, while we keep platform behavior portable across POSIX systems.
- Bad, because results must cross a process boundary, and cancellation and errors must be mapped twice.

### A Read-Only Connection Alone

The adapter would open the file with `mode=ro` and run the query as written.

- Good, because it is one line of code.
- Bad, because the prototype wrote files through such a connection: `ATTACH` created a file and `VACUUM INTO` copied the database.
- Bad, because it does nothing about nondeterministic functions, runaway queries, or untyped output.

## Open Questions and Further Research

- How is "temporary space is capped" implemented?
  SQLite documents no direct cap on temporary disk space; its nearest controls are `PRAGMA temp_store`, `PRAGMA max_page_count`, and the hard heap limit ([PRAGMA documentation](https://www.sqlite.org/pragma.html)), while DuckDB has `max_temp_directory_size`.
  A prototype should measure whether `temp_store=MEMORY` with a hard heap limit bounds a large sort without failing ordinary ChEMBL queries.

    (research priority: high)

- How does the ShareAlike term of CC BY-SA 3.0 apply to a lock that records query results, or to a bundle that carries them?
  The [license deed](https://creativecommons.org/licenses/by-sa/3.0/) requires that adaptations be distributed "under the same license as the original", and whether a filtered table is an adaptation is a legal question that the license engine ([ADR 0030](0030-license-engine.md)) answers conservatively.
  (research priority: high)
- Should the adapter also set `PRAGMA mmap_size=0` and a hard heap limit, which SQLite's [security guidance](https://www.sqlite.org/security.html) lists for untrusted files and untrusted SQL?
  The rule does not name them, and adding them would be a new decision.
  (research priority: medium)
- What step budget suits real ChEMBL queries?
  Too low a budget fails legitimate joins over 24 million activities, and too high a budget lets a hostile query hold a run for hours.
  We would measure the virtual-machine step counts of a set of representative queries on ChEMBL 37.
  (research priority: medium)
- Which built-in functions belong on the deterministic allowlist, and how does it track new SQLite releases?
  The [deterministic functions page](https://www.sqlite.org/deterministic.html) gives examples, not a complete list, so we would derive the list from SQLite's function flags for each supported version.
  (research priority: medium)
- How do the SQLite versions in our supported Python builds change results for the named constructs?
  Kahan-Babushka-Neumaier summation arrived in 3.43.0, and a lock records the SQLite version so that a reader can see the difference.
  A test matrix over the versions that conda-forge and the platforms ship would show the spread.
  (research priority: medium)
- Is `quick_check` enough, or should an untrusted file get `integrity_check`?
  The `integrity_check` pragma also checks indexes against tables and runs in O(N log N) time rather than O(N), which matters on 30 gigabytes.
  A timing on ChEMBL 37 would show that cost.
  (research priority: low)
- Would ChEMBL's PostgreSQL dump, at 1.9G compressed against 5.4G for SQLite, ever be worth supporting?
  It would need a PostgreSQL server, which is outside what a command-line tool can assume.
  (research priority: low)

## Related Decisions

- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, which keeps the recipe's query field.
- [ADR 0009](0009-anyio-for-concurrency.md): the async runtime contract, whose cancellation the progress handler polls.
- [ADR 0018](0018-canonical-json-and-number-domain.md): the value mapping that supplies the declared column types.
- [ADR 0026](0026-as-of-tiers.md): the `exact` tier, which deterministic queries reach.
- [ADR 0030](0030-license-engine.md): the license engine, which labels ChEMBL records CC BY-SA 3.0.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store, the disk preflight for the archive, and `tmp/`.

## References

1. [Downloads](https://chembl.gitbook.io/chembl-interface-documentation/downloads).
   ChEMBL interface documentation, EMBL-EBI, release 37 of May 2026.
   Accessed 2026-11-28.
2. [Index of /pub/databases/chembl/ChEMBLdb/releases/chembl_37](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/).
   EMBL-EBI, ChEMBL release 37.
   Accessed 2026-11-28.
3. [ChEMBL 37 README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/README).
   EMBL-EBI, ChEMBL release 37.
   Accessed 2026-11-28.
4. [ChEMBL 37 Release Notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/chembl_37_release_notes.txt).
   EMBL-EBI, May 2026.
   Accessed 2026-11-28.
5. [About](https://chembl.gitbook.io/chembl-interface-documentation/about).
   ChEMBL interface documentation, EMBL-EBI, undated.
   Accessed 2026-11-28.
6. [ChEMBL latest README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README).
   EMBL-EBI, release chembl_37.
   Accessed 2026-11-28.
7. [URI Filenames in SQLite](https://www.sqlite.org/uri.html).
   SQLite, page updated 2026-11-18.
   Accessed 2026-11-28.
8. [Read-only main database and attached writable database](https://sqlite.org/forum/info/64974a312359c7f4b1dbdee474e7c866b4da80fa8391812cd5ea7b1227d22d31).
   SQLite Forum, posts of 2022-08-11 to 2023-06-12.
   Accessed 2026-11-28.
9. [Database Connection Configuration Options](https://www.sqlite.org/c3ref/c_dbconfig_defensive.html).
   SQLite, current documentation.
   Accessed 2026-11-28.
10. [Release History of SQLite](https://www.sqlite.org/changes.html).
    SQLite, current documentation.
    Accessed 2026-11-28.
11. [VACUUM Documentation](https://www.sqlite.org/lang_vacuum.html).
    SQLite, page updated 2025-07-12.
    Accessed 2026-11-28.
12. [Pragma Statements Supported by SQLite](https://www.sqlite.org/pragma.html).
    SQLite, page updated 2026-11-18.
    Accessed 2026-11-28.
13. [Datatypes in SQLite](https://www.sqlite.org/datatype3.html).
    SQLite, current documentation.
    Accessed 2026-11-28.
14. [Forum reply on sum() and Kahan-Babushka-Neumaier summation](https://sqlite.org/forum/forumpost/23b8688ef4).
    SQLite Forum, March 19, 2024.
    Accessed 2026-11-28.
15. [Built-in Aggregate Functions](https://www.sqlite.org/lang_aggfunc.html).
    SQLite, page updated 2025-11-13.
    Accessed 2026-11-28.
16. [Deterministic SQL Functions](https://www.sqlite.org/deterministic.html).
    SQLite, page updated 2026-05-20.
    Accessed 2026-11-28.
17. [ChEMBL Data Web Services](https://chembl.gitbook.io/chembl-interface-documentation/web-services/chembl-data-web-services).
    ChEMBL interface documentation, EMBL-EBI, undated.
    Accessed 2026-11-28.
18. [chembl_webresource_client](https://github.com/chembl/chembl_webresource_client).
    ChEMBL group, EMBL-EBI, GitHub repository.
    Accessed 2026-11-28.
19. [ChEMBL Web Services: Streamlining Access to Drug Discovery Data and Utilities](https://pmc.ncbi.nlm.nih.gov/articles/PMC4489243/).
    Mark Davies et al., Nucleic Acids Research 43(W1), April 16, 2015.
    Accessed 2026-11-28.
20. [chembl_webresource_client `settings.py`](https://raw.githubusercontent.com/chembl/chembl_webresource_client/master/chembl_webresource_client/settings.py).
    ChEMBL group, EMBL-EBI, master branch, commit of 2022-05-13.
    Accessed 2026-11-28.
21. [Defense Against the Dark Arts](https://www.sqlite.org/security.html).
    SQLite, page updated 2026-07-10.
    Accessed 2026-11-28.
22. [Compile-Time Authorization Callbacks](https://www.sqlite.org/c3ref/set_authorizer.html).
    SQLite, current documentation.
    Accessed 2026-11-28.
23. [sqlite3: DB-API 2.0 Interface for SQLite Databases](https://docs.python.org/3/library/sqlite3.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
24. [Running SQL Queries](https://docs.datasette.io/en/stable/sql_queries.html).
    Datasette documentation, stable.
    Accessed 2026-11-28.
25. [Settings](https://docs.datasette.io/en/stable/settings.html).
    Datasette documentation, stable.
    Accessed 2026-11-28.
26. [Securing DuckDB](https://duckdb.org/docs/2.0/operations_manual/securing_duckdb/overview.html).
    DuckDB documentation, version 2.0.
    Accessed 2026-11-28.
27. [Attribution-ShareAlike 3.0 Unported deed](https://creativecommons.org/licenses/by-sa/3.0/).
    Creative Commons.
    Accessed 2026-11-28.
