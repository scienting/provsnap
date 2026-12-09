# ADR 0099: The ChEMBL SQLite Release Adapter and Query Sandbox

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add the built-in `chembl` adapter in `src/provsnap/sources/chembl/` and its hardened read-only SQLite query sandbox in `src/provsnap/_store/sandbox.py`.
Every recipe query becomes a dynamic `exact` record set with `inputs = "listed"`, verified against the release `checksums.txt` and licensed `CC-BY-SA-3.0`.
We allow `provsnap._store.sandbox` alongside `provsnap._store.catalog` in the layering guard so no SQLite object crosses a port into the adapter layer.

## Context and Problem Statement

[ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md) fixes the ChEMBL query contract, column declarations, and SQLite sandbox controls.
[ADR 0061](0061-named-files-only-on-file-hosts.md) requires named files only on `ftp.ebi.ac.uk`, never directory listings.
ChEMBL record sets are declared dynamically per recipe query rather than fixed on the adapter class.
The engine and contract suite therefore need a dynamic record-set hook and a safe port for running sandboxed SQL over a stored release tarball.

## Decision Outcome

We implement `ChemblAdapter` under `src/provsnap/sources/chembl/` and register `"chembl"` in `BUILT_IN_ADAPTERS`.

### Release Discovery and Checksum Pinning

1. `resolve` reads `https://www.ebi.ac.uk/chembl/api/data/status.json` and merges the latest observed release with our historical EMBL-EBI release table so both `release` and `as_of` pins resolve without scraping `ftp.ebi.ac.uk`.
2. When a recipe states a ChEMBL query `sources` filter, `load_listed` reads `https://www.ebi.ac.uk/chembl/api/data/source.json?limit=1000` so recipe normalization validates every `src_id`.
3. `plan` fetches `checksums.txt` for the pinned release and plans one `ResponseClass.FILE` download for `chembl_<release>_sqlite.tar.gz` as a pinned artifact.
4. `normalize` verifies the archive's `raw_sha256` against `checksums.txt`, unpacks the single `.db` file once into a temporary staging directory (refusing path traversal and link members), runs every query under `run_sandboxed_query`, applies `src_id` and `public_year` window filters, and deletes the unpacked database before returning.

### SQLite Sandbox and Layering

`src/provsnap/_store/sandbox.py` enforces every ADR 0036 control: regular-file `O_NOFOLLOW` open, `mode=ro&immutable=1`, `SQLITE_LIMIT_ATTACHED = 0`, `SQLITE_DBCONFIG_DEFENSIVE = True`, `SQLITE_DBCONFIG_TRUSTED_SCHEMA = False`, `SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION = False`, `PRAGMA query_only = ON`, `PRAGMA mmap_size = 0`, `PRAGMA temp_store = MEMORY`, `PRAGMA quick_check(1)`, a deterministic function allowlist authorizer, a step-budget progress handler with cancellation polling, single-statement execution, and strict type checks against each query's declared schema.
`RunContext.query_sqlite` bridges the adapter to the sandbox so `src/provsnap/sources/chembl/` never imports `sqlite3` or `provsnap._store`.

### Licensing

`src/provsnap/licenses/registry.toml` defines `chembl.query` under `CC-BY-SA-3.0`, and `LicenseTagger` applies that rule to every dynamic `chembl.<query_name>` record set.

## Related Decisions

- [ADR 0008](0008-pure-core-behind-six-ports.md): ports keeping SQLite behind the store layer.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL query contract and SQL sandbox.
- [ADR 0061](0061-named-files-only-on-file-hosts.md): named files only on EMBL-EBI file hosts.
- [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md): the layering guard confining SQLite imports.
