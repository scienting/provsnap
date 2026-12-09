# API Reference

This page lists the public Python interface by hand.
A name that does not appear here is private and may change without notice.

The top-level package exposes `lock`, `verify`, `licenses`, `read_table`, `bundle`, `sync`, `diff`, `derive`, `export`, `LockResult`, `VerifyReport`, `LicenseReport`, `BundleResult`, `SyncResult`, `DiffReport`, `ExportResult`, `ProvsnapError`, and `__version__`, and `provsnap.aio` exposes the coroutine forms of `lock`, `verify`, `licenses`, `read_table`, `bundle`, `sync`, `diff`, `derive`, and `export`.
The adapter protocol (`provsnap.sources`) and contract suite (`provsnap.testing`) are provisional until release 0.2.

## Synchronous Interface

::: provsnap
    options:
      members:
        - __version__
        - lock
        - verify
        - licenses
        - read_table
        - bundle
        - sync
        - diff
        - derive
        - export
        - LockResult
        - VerifyReport
        - LicenseReport
        - BundleResult
        - SyncResult
        - DiffReport
        - ExportResult
        - ProvsnapError

## Asynchronous Interface

::: provsnap.aio
    options:
      members:
        - lock
        - verify
        - licenses
        - read_table
        - bundle
        - sync
        - diff
        - derive
        - export
