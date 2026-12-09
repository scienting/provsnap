# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The disk edge: blobs, tables, snapshots, their catalog, and the run journal.

The store is a directory, `$PROVSNAP_HOME` or a default in the user's data
directory. It keeps each raw file once under its SHA-256, read-only, each
record set's table once under its record-set digest, and each snapshot's
lock under its snapshot ID. An SQLite catalog indexes the files and can be
rebuilt from them (ADR 0037, ADR 0087). Its modules
implement the `BlobStore`, `TableStore`, `Catalog`, and `SnapshotCatalog`
ports of `provsnap._ports` (ADR 0008).

- `errors`: the store's typed errors, each in one family of the core.
- `layout`: the pure path rules, from the store's default location to
  every path below its root.
- `disk`: the one seam through which the store makes its system calls,
  with the checks of what it opens below the root.
- `files`: the store's file rules on that seam: temporary files, the four
  steps of a write, read-only blobs, the hashing reader, and free space.
- `catalog`: `SqliteCatalog`, the SQLite index over the files, which
  implements the `Catalog` and `SnapshotCatalog` ports.
- `journal`: each run's ID, its journal, and the sink that feeds the
  journal the network's events.
- `lock`: the store lock, shared by every run and exclusive for `gc` and
  the rebuild.
- `gc`: the pure rule that selects what `gc` removes.
- `maintenance`: the operations under the exclusive store lock, the
  removals of `gc` and the rebuild of the catalog.
- `blobs`: `StoreBlobs`, the blob store of one run over the files and the
  catalog, which implements the `BlobStore` port.
- `tables`: the record sets' tables over the files, sorted, hashed, and
  verified, which implements the `TableStore` port.
- `snapshots`: the one writer of a snapshot's directory: its retrieval
  manifest, its lock, which the strict lock reader must accept, and a link
  to its run's journal; and the readers of the referenced set and of a
  manifest.
- `store`: `open_run`, which opens one store for one run, and `open_read`,
  which opens it for reading only, each closing its parts on every exit
  path.

The pure core imports nothing from here, so it stays free of disk access,
and the network edge imports nothing from here at run time (ADR 0066).
"""
