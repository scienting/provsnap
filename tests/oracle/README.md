# Independent Verifier

A second implementation of the lock format's digests, used as a test oracle.
From a lock and its records as JSON Lines, it recomputes every digest by following the normative lock-v1 specification, which `docs/spec/README.md` describes.
The tests here check it against the specification's known-answer vectors in `docs/spec/lock-v1-vectors.json`.

A verifier that shares code with provsnap would share its mistakes, so three rules keep it independent:

- It uses the Python standard library only.
- It is written from the specification, without reading `src/provsnap/`.
- It never imports provsnap.
  `tests/unit/test_conventions.py` fails on any import of provsnap in this directory.

The differential tests that compare the verifier with provsnap import both, so they live in `tests/property/`.

## Verifying a Lock Without Provsnap

The verifier is the `lockv1` package in this directory.
It needs only Python 3.12 or later, so a third party can copy the directory and run it beside the files to check:

```console
$ python -m lockv1 snapshot.lock \
    --record-set rcsb.entries entries.schema.json entries.jsonl \
    --artifact chembl chembl_37_sqlite.tar.gz chembl_37_sqlite.tar.gz \
    --described-file pdb_00001abc_xyz_v1-2.cif.gz
```

Each `--record-set` names one record set of the lock, its schema description as JSON, and its records in the record carrier of the specification.
That carrier is JSON Lines in UTF-8: one object per record and a linefeed after each, with a member for every described column and `_license`.
Each `--artifact` names a pinned artifact by its source and file name, and gives its bytes.
Each `--described-file` gives a file that a record pins through a `structure.file` column.
The verifier reads the lock strictly, recomputes every schema hash, record hash, data root, license root, and record count, both IDs, and the `content_sha256` of each file given, and prints a JSON report.
It exits with 0 when everything matches, 4 when a digest differs, and 2 when an input is rejected, unreadable, or missing.

## Tests

- `test_vectors.py` reproduces every known-answer vector in `docs/spec/lock-v1-vectors.json`: the canonical bytes and digest of each accepted vector, and the error condition of each rejected one.
  It fails for a vector that no check takes and for any member of a vector that no check reads.
- `test_verifier.py` verifies the example lock of the specification from files, as a third party would, and checks that a changed record, license, or lock fails.
- `example.py`, which both use, reads the vector file once and gathers the inputs behind the example lock.

## When It Runs

In `pixi run check` and `pixi run test`, in every test environment: Python 3.12 to 3.15, and Python 3.12 with the lowest supported dependency versions.
The network guard applies.
