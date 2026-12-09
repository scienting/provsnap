# ADR 0086: A Record-Set Table Is One Sorted Parquet File Under Its Record-Set Digest, Verified by Its Records Before It Is Trusted, and Read in One Mode

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

Each record set's table is one read-only Parquet file under the 64 hexadecimal digits of its record-set digest, compressed with `zstd` and written with page checksums.
Its rows are sorted by `_id` in byte order, and its schema description is in the file's metadata.
A table is verified by its records and never by its bytes: verification recomputes every record hash from the stored values and the stored description, then the count, both roots, and the record-set digest.
Both `verify` and a `lock` that would reuse a stored table run it.
Every read of a table, in provsnap and in its tests, uses one mode: a `ParquetFile` with pre-buffering off and page checksums verified, read in batches with Arrow's threads off.
We chose this because [ADR 0023](0023-record-set-root-merkle-tree.md) and [ADR 0037](0037-store-and-catalog-consistency.md) key a table by its record-set digest and take identity from the roots, never from Parquet's bytes.
And reads with Arrow's defaults, from memory or a file object that Python owns, aborted or hung a process at exit in some runs.
That tables sit behind the `TableStore` port under their record-set digest, sorted by `_id` with `zstd` and with sorted runs above a stated size, and are verified against their digest, transcribes decisions we have made.
The table's format, the port's methods, the description derived from a declaration, the stated size, verification by records and before reuse, and the one read mode are proposed and not yet approved.
So are the columns that the engine adds, with the tagging step alone writing `_license` and `_license_rule`, and the codes that a failed table gives, `store.table_unreadable` among them.
We approve or change them with the engine milestone's batch of records.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) set the rules for tables: they sit behind the `TableStore` port of [ADR 0008](0008-pure-core-behind-six-ports.md), keyed as [ADR 0023](0023-record-set-root-merkle-tree.md) sets out, and "Parquet rows sort by `_id`, with `zstd` compression".
Tables sort in memory up to a stated size, above which the writer writes sorted runs, and "Identity comes from the root hash, never from the Parquet bytes".
[ADR 0023](0023-record-set-root-merkle-tree.md) stores a table under its record-set digest, the digest of an object that holds the data root, the schema hash, and the license root, not under the data root.
[ADR 0081](0081-record-set-tables-land-in-m3a.md) brings the port and its Parquet implementation in the engine milestone, M3a, and [ADR 0078](0078-store-paths-location-and-run-id.md) places tables under `tables/`.
[ADR 0037](0037-store-and-catalog-consistency.md) left the stated size open, and noted a prototype's per-record state of fixed-width digests, 0.78 gigabytes packed for 24.5 million rows.

The lock specification leaves the table's format to us.
Its section "Columns and Names" lists the nine reserved columns of a stored record set, and gives the types of `_id`, `_public_on`, `_public_precision`, `_license`, and `_record_sha256`, but leaves blank those of `_source`, `_release`, `_artifact`, and `_license_rule`.
Its section "The Description" says that the schema description "is independent of any library's schema format", and that "How a table file carries it is defined with the table format, outside this document".
A record set without its description cannot be verified.
Its section "The Index" requires that a stored index be in strictly ascending `_id` order, rejecting a repeated `_id` with `record.duplicate_id` and a row out of order with `index.unsorted`, and that an index that disagrees with its lock be rejected with `index.lock_mismatch`, an integrity failure.
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) has an adapter declare an Apache Arrow schema for each record set, so the description must be derived from that declaration ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)).

Our threat model asks that tables read from the store be verified against their record-set digest before `bundle` or `export` writes them, as [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md) restates.
The threat it answers is a byte changed without changing a file's size, by another user, a restored backup, or bit rot, which a run that reused the file would pin into a new, self-consistent snapshot ID.
`verify` must check every table that a lock's `content` names ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)), and a `lock` that finds a table already stored under its digest would otherwise trust it unread.

Arrow's Parquet reader has several modes, and their defaults matter here.
`ParquetFile` pre-buffers by default, and with pre-buffering "Arrow will use a background I/O thread pool"; `page_checksum_verification` is off by default; and `iter_batches` reads columns on several threads unless `use_threads` is false ([pyarrow `ParquetFile`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.ParquetFile.html)).
On the writing side, `write_page_checksum` is off by default, and "Page checksums enable detection of data corruption, which might occur during transmission or in the storage" ([pyarrow `write_table`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html)).
`sorting_columns` only records a sort order in the metadata, since "The writer does not sort the data nor does it verify that the data is sorted", and the default compression is Snappy.

Our probes on the locked interpreters found three facts.
First, in our probe on Python 3.12.16 with pyarrow 26.0.1, each of ten bytes flipped across a data page of a table written with page checksums failed the read with `OSError` when the checksums were verified.
Without verification, seven of the ten decoded silently to other values and three failed in the decompressor.
Second, a byte flipped in a place that no decoded value comes from, such as a statistic, changed no decoded value with verification or without it.
Third, a child process that read a Parquet table with Arrow's defaults, from memory or a file object that Python owns, could fail at its exit.
In some runs it aborted after its last line with `SIGABRT` on Python 3.12, and in others it did not exit on Python 3.15.
In twenty fresh children for each interpreter, `pq.read_table` from an `io.BytesIO` failed in 11, 9, and 13 runs on Python 3.12, Python 3.15, and the environment of our oldest supported dependencies, with pyarrow 26.0.1, 26.0.1, and 26.0.0, and from a file object that Python opened on a descriptor in 11, 11, and 8.
With pre-buffering alone off, the read from that file object still failed in 3 and 8 of 20 runs on Python 3.12 and 3.15.
The mode that this record chooses failed in none of 150 runs across the three environments, 60, 60, and 30, and `pq.read_table` on the same file object, with Arrow's threads and pre-buffering both off, failed in none of 150 more.
A repeat for this record, with a table of 5,000 rows read once in each fresh child, failed in 12 and 7 of 20 runs with the defaults on Python 3.12.16 and 3.15.2 with pyarrow 26.0.1, and in none of 20 on each in the mode below.
A short sleep or `os._exit` before the end hid the fault, which points at a race between Arrow's background threads and the interpreter's shutdown; we have not read Arrow's or CPython's sources to confirm it.
A file object that Arrow opens itself avoids the fault, but it opens the file by path, which the store does not do below its root ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)).

So the question this record answers is what a stored table looks like, how it is written and sorted, how it is verified and when, and how it is read.

## Decision Drivers

- A table's identity is its record-set digest, which no library version can change, never its file's bytes ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A table carries everything needed to verify it, its description included, as the lock specification requires.
- A table changed on disk is never trusted, whether `verify` reads it or a `lock` would reuse it.
- A flipped page fails with a clear error before any record is hashed.
- Sorting a large record set does not need memory in proportion to its size.
- No read of a table can abort or hang the process at exit, in provsnap or in its tests.
- An independent witness, written from the specification and these records alone, can read and check a table.

## Prior Art and Market

Sorting beyond memory, and checking stored bytes, are old problems with known answers.

- **GNU `sort`:** `--buffer-size` sets "a main-memory sort buffer of the given SIZE", and input beyond it goes to temporary files under `--temporary-directory`.
  When it has more sorted inputs to merge than it merges at once, it merges them in groups, "saving the result in a temporary file" ([`sort` invocation](https://www.gnu.org/software/coreutils/sort)).
  Its order follows the locale unless `LC_ALL=C` gives "the traditional sort order that uses native byte values".
  We read version 9.11 of the GNU core utilities in the installed copy.
- **Parquet through pyarrow:** page checksums are written and verified only when asked, and a sort order is metadata that the writer neither produces nor checks ([pyarrow `write_table`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html)).
  We read pyarrow 26.0.1 in the installed copy.
- **Git:** `git fsck` "Verifies the connectivity and validity of the objects in the database", and reports `hash mismatch` for an object "whose hash doesn't match the object database value", which "indicates a serious data integrity problem" ([`git-fsck`](https://git-scm.com/docs/git-fsck)).
  `git verify-pack` reads a pack's index file and verifies both the index and "the corresponding pack file" ([`git-verify-pack`](https://git-scm.com/docs/git-verify-pack)).
  We read Git 2.54.0 in the installed copy.
- **Content-addressed stores:** how Git, Nix, Bazel, IPFS, DVC, and `uv` address, keep, and collect stored files is compared in [ADR 0037](0037-store-and-catalog-consistency.md).

| Tool | How it sorts beyond memory | How stored bytes are checked | What the identity covers |
| --- | --- | --- | --- |
| GNU `sort` | A memory buffer, then temporary files merged in groups | Not applicable | Not applicable |
| Parquet through pyarrow | The writer does not sort | Page checksums, off by default when writing and reading | Not applicable |
| Git | Not applicable | `git fsck` hashes each object again | The object's content |
| Provsnap's tables | In memory up to 256 MiB, then sorted runs merged | Page checksums on every read, then every record hashed again | The record-set digest, over the roots and the schema hash |

Provsnap sorts as GNU `sort` does, in byte order whatever the locale, and verifies as `git fsck` does, by recomputing identity from content, never by trusting a stored digest.
The people who care are those who reuse a store for months, on a cluster or a laptop, and who must know that a table changed on disk will never be pinned into a lock or shipped in a bundle.

## Considered Options

1. One sorted Parquet file per record-set digest, with its description in its metadata, verified by its records before it is trusted, and read in one mode (chosen).
2. A nullable string for the license rule, `_license_rule`.
3. A directory of unmerged sorted parts.
4. A table verified by a digest of its file's bytes.
5. A stored table trusted on reuse without verification.
6. Tables read with Arrow's defaults.

## Decision Outcome

We chose option 1.
One sorted file is what `verify` and an independent witness read most simply, in `_id` order, in one pass that checks the order as the lock specification requires.
Page checksums written and verified on every read catch a flipped page with a clear error before any record is hashed.
Recomputing every record hash then catches what a checksum cannot, such as a page rewritten with a valid checksum.
Verifying by records, rather than by a file digest that no lock holds, keeps the identity where [ADR 0037](0037-store-and-catalog-consistency.md) puts it, and lets a new pyarrow write different bytes for the same records.
A list of rule IDs in `_license_rule` keeps every rule that the license engine returns for a record.
The one read mode never failed in our probes, opens the file through the store's own descriptor, reads in bounded batches, and verifies every page's checksum, and one mode is simpler for a guard to check than several.

### Rules

#### Rules We Have Decided

- Record-set tables sit behind the `TableStore` port, and the engine milestone builds its Parquet implementation ([ADR 0008](0008-pure-core-behind-six-ports.md), [ADR 0081](0081-record-set-tables-land-in-m3a.md)).
- A table is stored under `tables/`, keyed by its record-set digest, not by its data root ([ADR 0023](0023-record-set-root-merkle-tree.md), [ADR 0078](0078-store-paths-location-and-run-id.md)).
- A table enters the store by the four steps of [ADR 0037](0037-store-and-catalog-consistency.md): written under `tmp/`, synced, renamed into place, and its directory synced.
- A table's rows sort by `_id`, and it is compressed with `zstd`; a table sorts in memory up to a stated size, and above it the writer writes sorted runs ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A table's identity comes from its roots, never from its Parquet bytes ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A stored record set has the nine reserved columns of the lock specification's section "Columns and Names", and its index, the columns `_id`, `_record_sha256`, `_public_on`, `_public_precision`, and `_license`, is enough to compute its record count and both roots ([ADR 0023](0023-record-set-root-merkle-tree.md)).
- An index that disagrees with its lock is the integrity failure `index.lock_mismatch`, exit 4; a repeated `_id` is `record.duplicate_id`; and an `_id` out of order in a stored index is `index.unsorted` (the lock specification's section "The Index").
- A table read from the store is verified against its record-set digest before `bundle` or `export` writes it, in the milestones that build them ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
- `verify` checks the table of each record set that the lock's `content` names ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
- Work on tables in worker threads stays interruptible: the writer, the sorter, the reader, and the verifier poll for cancellation between batches ([ADR 0009](0009-anyio-for-concurrency.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The derived description.**
  A record set's schema description is derived from its declaration ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)): the declared Arrow schema gives each column's name, type, and nullability, and the declaration adds each column's role with its members and whether it is hashed.
  `_record_sha256` and the other columns that the lock specification leaves out of the description are not part of it.
  The derived description goes through the strict schema reader of provsnap's core, so that the engine and the contract suite refuse a declaration whose description a reader would refuse.
- **The file.**
  A table is one file, `tables/<64 hexadecimal digits of the record-set digest>/records.parquet`, of mode 0444, in a directory with the store's directory mode that holds nothing else.
  It is compressed with `zstd`, and its page checksums are written, and verified on every read.
- **Its metadata.**
  The file's key-value metadata holds the schema description as canonical JSON under `provsnap.schema`, the record set's name under `provsnap.record_set`, and the table format's version, `1`, under `provsnap.table_format`.
  The name is informative: two record sets with one description and the same records, such as two empty ones, share a digest and a directory, so no reader fails on the stored name.
- **The reserved columns' types.**
  `_source` is a string, never null.
  `_release` is a string, null for a rolling pin.
  `_artifact` is the `raw_sha256` digest string of the blob that the record came from, never null.
  `_license` is a string, never null.
  `_license_rule` is a list of strings, never null: the assignment's rule IDs, sorted, and empty when there are none.
  `_record_sha256` is a string, never null.
- **The columns the engine adds.**
  The engine adds `_source`, `_release`, and `_artifact` to each batch, the tagging step alone writes `_license` and `_license_rule` ([ADR 0091](0091-shipped-license-registry.md)), and the engine computes `_record_sha256` with the core's record hash.
- **Sorting.**
  The table store sorts the rows by `_id` in byte order, and rejects a repeated `_id` with `record.duplicate_id`.
  It sorts in memory up to 256 MiB of Arrow buffers for a record set, and above that it writes sorted runs and merges them.
  A table being written is `tmp/table-<32 hexadecimal digits>`, and a sorted run is `tmp/run-<32 hexadecimal digits>`, two new kinds of temporary file under the rules of [ADR 0073](0073-store-permissions-temporaries-and-modes.md).
- **The port.**
  `TableStore` writes one record set's rows, received in batches with their reserved columns, sorted by `_id`, and returns the stored table's record count and its data root, license root, and record-set digest.
  It finds a table by record-set digest, reads a table's rows back in batches in `_id` order, and verifies a table against a digest, naming the record set when it fails.
  It adds no catalog row, which its caller adds ([ADR 0087](0087-catalog-version-2-and-referenced-set.md)), and `src/provsnap/_store/tables.py` imports no catalog.
- **Verification by records.**
  Verifying a table recomputes every record hash from the stored values and the stored description, then the count, both roots, and the record-set digest, and compares them with the digest that the table is stored under.
  A byte that changes no decoded value, such as one in a statistic, changes no record and is not an integrity failure, and no reader of the engine milestone filters rows by a file's statistics.
- **What a failure is.**
  For `verify`, a count or a root that differs from the lock's is `index.lock_mismatch`, rows out of `_id` order are `index.unsorted`, and a repeated `_id` is `record.duplicate_id`, each with the store as its origin, exit 4.
  A file that cannot be decoded, or whose stored description is not the lock's, is `store.table_unreadable`, an integrity failure, exit 4, a code that [ADR 0090](0090-command-line-interface-and-python-api.md) lists.
  Each names the record set.
  For a `lock` that would reuse the table, any failure is a table to replace, and for the rebuild of the catalog it is a table left without a row ([ADR 0087](0087-catalog-version-2-and-referenced-set.md)).
- **Verification before reuse.**
  A `lock` whose table's digest is already stored reads the stored table back and verifies it against the digest, and replaces it when it fails, as a promotion heals a blob ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
- **One read mode.**
  Every Parquet read uses `pq.ParquetFile(f, pre_buffer=False, page_checksum_verification=True)` and `iter_batches(..., use_threads=False)`.
  Every Parquet read in provsnap is in `src/provsnap/_store/tables.py`, and opens the file through the store's descriptor walk, which follows no link ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)).
  The rule binds provsnap, its tests, and the independent table witness in `tests/tablecheck/`.
  A file's metadata and schema come from the `metadata` and `schema_arrow` of the allowed `ParquetFile`, in provsnap as in the tests.
  A guard checks the rule over `src/` and `tests/` ([ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md)), and allows only this mode: rows are read only through `iter_batches(..., use_threads=False)` on a `ParquetFile` built with both keywords.
  It refuses `read`, `read_row_group`, and `read_row_groups` of a `ParquetFile` in any form, and `pq.read_table`, `read_pandas`, `ParquetDataset`, `scan_contents`, `pyarrow.dataset`, `pq.read_metadata`, and `pq.read_schema`.
  In `src/` it allows a `ParquetFile` only in `src/provsnap/_store/tables.py`.

### Consequences

- Good: a table's identity survives a change of pyarrow version, since only its records count.
- Good: a flipped page fails at once with a checksum error, and any change that leaves the checksums valid still fails the recomputed roots.
- Good: a `lock` never pins a damaged table into a new snapshot, and it repairs one it finds.
- Good: a table holds its own description, so a reader with only the file and the lock can verify it, which the independent witness does.
- Good: the read mode holds memory to one batch at a time and leaves no Arrow thread running at the process's exit.
- Bad: verification hashes every record and builds both trees on every `verify` and every reuse.
  At the 81,000 records of 14 columns a second that [ADR 0018](0018-canonical-json-and-number-domain.md) records, a record set of 24.5 million records takes about five minutes on one core.
- Bad: reads with Arrow's threads off are slower than reads with them on, for large tables.
- Bad: a sort above 256 MiB writes its runs to disk, which costs disk space and time, and the preflight of [ADR 0076](0076-disk-space-before-and-during-a-run.md) does not yet count them.
- Neutral: two record sets that share a digest share one file, so the stored name is the first writer's, which is why no reader trusts it.
- Risk: the cause of the exit-time fault is unknown, so a later pyarrow could bring it back through another path; the guard is where we would notice it.

### Confirmation

The engine milestone's tests check these rules, those proposed for approval among them; none of them exists yet on `dev`, and each arrives with the code it tests.

- The table store's tests check a round trip of a record set through the store and the witness, and a repeated `_id` refused.
  They also check that a sort with a stated size of a few rows writes runs and gives the same table as a sort in memory.
- A test flips one byte of a data page of a stored table, located by the file's metadata, and expects `verify` to exit 4 and name the record set.
  A test of reuse expects a damaged table to be replaced and the same snapshot ID.
- Thirty child processes on Python 3.12 and thirty on Python 3.15 each read a table once and exit, and every one must exit 0 within 10 seconds.
  Whether the exit-time fault shows depends on timing, so this test checks only that children exit; the guard below is the witness of the one read mode.
- `tests/tablecheck/`, written from the lock specification, this record, and the engine milestone's other records without reading `src/provsnap/_store/tables.py`, checks each table's path, mode, reserved columns and their types, sort order, and description, and hands its records to the blind verifier of [ADR 0016](0016-normative-specification-and-blind-verifier.md).
- The guard of [ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md) runs over the repository and fails any Parquet read outside the one mode, with a self-test for each form that it refuses.
- The engine milestone's review shows the tests failing when `verify` trusts a table's stored digest, when `lock` reuses a stored table unverified, and, through the guard, when tables are read with `pq.read_table` from memory with Arrow's defaults.

## Pros and Cons of the Options

### One Sorted File, Verified by Its Records, Read in One Mode

The rules above.

- Good, because one file in `_id` order is the simplest thing to read, verify, and witness.
- Good, because the list of rule IDs keeps every rule that a record's license came from.
- Bad, because a large record set is merged once more after its sorted runs, before the file is placed.

### A Nullable String for the License Rule

Store one rule ID, or null, in `_license_rule`.

- Good, because a string is simpler to read and to show.
- Bad, because a record with several license keys can match several rules ([ADR 0030](0030-license-engine.md)), as PubChem's annotations will, and one string cannot hold them.

### A Directory of Unmerged Sorted Parts

Keep the sorted runs as the table, with no final merge.

- Good, because the writer would skip a merge.
- Bad, because every reader would then merge to read in `_id` order, and the independent witness would need the same merge.

### Verification by a Digest of the File's Bytes

Record an SHA-256 of each table file and compare it on every read.

- Good, because one pass over the file would check it.
- Bad, because no lock holds such a digest, so `verify` would trust a value that the store itself wrote.
- Bad, because a new pyarrow can write different bytes for the same records, so the digest would tie a store to one writer.

### A Stored Table Trusted on Reuse

A `lock` that finds a table under its digest uses it unread.

- Good, because a repeated `lock` of a large record set would be faster.
- Bad, because a table changed on disk would then be pinned into a new snapshot, the failure that our threat model names.

### Tables Read with Arrow's Defaults

Read with `pq.read_table`, pre-buffering and Arrow's threads on.

- Good, because reads of large tables would be faster.
- Bad, because a read from memory that Python owns aborted or hung the process at exit in a third to two thirds of our runs, on every interpreter we tried.
- Bad, because the reads with defaults that never failed in our probes open the file by path, which the store does not do below its root.

## Open Questions and Further Research

- What causes the abort and the hang at exit, and does a newer pyarrow or CPython fix it?
  Reading Arrow's thread pools and CPython's shutdown, and reporting a minimal case upstream, would tell us whether the one read mode can be relaxed (research priority: medium).
- Do `pq.read_metadata` and `pq.read_schema`, which build a `ParquetFile` with Arrow's defaults, fault at exit as the defaults' reads do?
  We have not run them, so the guard refuses both until a probe shows that they are safe (research priority: low).
- Is 256 MiB of Arrow buffers the right stated size for the sort?
  A measurement of memory and time for a full ChEMBL activity table, which [ADR 0037](0037-store-and-catalog-consistency.md) also asks for, would tell us (research priority: medium).
- Should verification before reuse be cheaper for very large tables, for example by checking page checksums alone on reuse and every record only in `verify`?
  Timings of both on the largest record sets of the provider milestones would show whether the cost matters (research priority: medium).
- Should the free-space preflight count a large sort's runs?
  The first record set above the stated size, likely ChEMBL's, would show how much space the runs take (research priority: low).
- If a later reader filters rows by a file's statistics, a flipped statistic could change its result without changing any record.
  Such a reader would have to verify the table first or ignore the statistics; the milestone that adds one decides (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `TableStore` port.
- [ADR 0009](0009-anyio-for-concurrency.md): the worker threads whose work polls for cancellation.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the blind verifier that the table witness feeds.
- [ADR 0018](0018-canonical-json-and-number-domain.md): the measured rate of hashing records.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the roots, the index, and the record-set digest that keys a table.
- [ADR 0030](0030-license-engine.md): the rules whose IDs `_license_rule` holds.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the declared Arrow schema that the description is derived from.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store's rules for tables, the four-step write, and identity from the roots.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the blob's heal, which a table's replacement follows, and the check before a bundle or an export.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the descriptor walk, the modes, and the temporary names.
- [ADR 0076](0076-disk-space-before-and-during-a-run.md): the preflight that does not count a sort's runs.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the `tables/` directory.
- [ADR 0081](0081-record-set-tables-land-in-m3a.md): tables and their port arrive in the engine milestone.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): the declaration that the description is derived from.
- [ADR 0087](0087-catalog-version-2-and-referenced-set.md): the record-set row that the caller adds, and the rebuild that verifies tables.
- [ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md): what `verify` requires and reports.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the error codes, `store.table_unreadable` among them.
- [ADR 0091](0091-shipped-license-registry.md): the tagging step that writes `_license` and `_license_rule`.
- [ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md): the guard of the one read mode.

## References

1. [pyarrow.parquet.ParquetFile](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.ParquetFile.html).
   Apache Arrow, pyarrow 26.0.1, read in the installed copy.
   Accessed 2026-12-07.
2. [pyarrow.parquet.write_table](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html).
   Apache Arrow, pyarrow 26.0.1, read in the installed copy.
   Accessed 2026-12-07.
3. [`sort` invocation](https://www.gnu.org/software/coreutils/sort).
   Free Software Foundation, manual of the GNU core utilities 9.11, read in the installed copy.
   Accessed 2026-12-07.
4. [git-fsck](https://git-scm.com/docs/git-fsck).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-07.
5. [git-verify-pack](https://git-scm.com/docs/git-verify-pack).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-07.
