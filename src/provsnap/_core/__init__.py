# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The pure core: functions of data, with no network, disk, clock, or randomness.

ADR 0008, A Pure Core Behind Six Ports, gives the reasons for that boundary.
Every digest in a `snapshot.lock` is computed here, as the lock specification
(`docs/spec/lock-v1.md`) defines it for lock version 1. The modules, in the
order the specification builds on them, each with the sections it implements:

- `errors`: the typed errors, one per error condition, and their exit codes
  ("Error Conditions" and "Exit Codes" in the lock specification).
- `canonical`: digest strings, text, canonical JSON, and the two lock IDs
  ("SHA-256 and Digest Strings", "Text and Unicode", "Canonical JSON",
  "Nesting Limit", and "The `snapshot_id` and `licensing_id` Identifiers" in
  the lock specification).
- `values`: dates, the type vocabulary, the value mapping, and source
  conversion ("Dates and Timestamps", "The Type Vocabulary", "The Mapping",
  and "Schema-Declared Typing" in the lock specification).
- `dates`: UTC dates, precision intervals, date windows and their outcomes,
  the `closed` flag, and lower-bound dates ("Date Semantics" and "The Window"
  in the lock specification).
- `arrow_types`: the Arrow types that carry each type name ("The Type
  Vocabulary" in the lock specification), and the schema description that a
  record set's declaration gives ("The Description" and "Field Attributes"
  in the lock specification). It imports pyarrow, as `adapters` does; the
  digest modules never import either.
- `license_ids`: the grammar of a license ID ("`licensing`" in the lock
  specification).
- `schema`: column names, schema descriptions, roles, and the schema hash
  ("Columns and Names", "Schema Description and the `schema_sha256` Digest",
  and "Sequence Record Sets" in the lock specification).
- `sequences`: the sequence digest and its join key ("The Digest" and "The
  Join Key" in the lock specification).
- `records`: the `_id`, the record object, and the record hash, with the
  value rules of roles and of sequence record sets ("Record Hash", "Role
  Rules", and "Sequence Record Sets" in the lock specification).
- `json_text`: nested payloads and the record carrier ("Nesting Limit",
  "Source-Text Columns and Computed Values", and "The Record Carrier" in the
  lock specification).
- `merkle`: the Merkle Tree Hash, the two roots, and the record-set digest
  ("Index, Roots, and the Record-Set Digest" in the lock specification).
- `artifacts`: `raw_sha256` and `content_sha256` ("Artifacts" in the lock
  specification), and `decode_gzip`, the same gzip decoder with a sink, for
  bytes that must be gzip.
- `licensing`: license facts, the license registry and its rules, the
  verdict, the export gate, and the `licensing` section of a lock
  ("`licensing`" and "The Verdict" in the lock specification).
- `model`: the strict, frozen base of every model, the field types of a lock,
  and the general rules of a lock document ("Top Level and General Rules" in
  the lock specification).
- `queries`: the query record sets of `chembl`: their schema, the `_id`
  and public date of a row ("Options of the Built-in Sources" in the lock
  specification).
- `selection`: sources, pins, selections, windows, the `options` of the
  built-in sources, and the accounting of `missing` ("Sources and Pins",
  "`select`", "The Window", and "Options of the Built-in Sources" in the lock
  specification).
- `derivation`: record sets, typed inputs, transforms, and the two
  derivations of provsnap 0.1 ("Record Sets" and "The Derivation Record" in
  the lock specification).
- `lock`: the lock document, `content`, artifacts, `context`, and the
  lock's JSON Schema ("Top Level and General Rules", "`content`", "The Lock
  Document: Artifacts", and "`context`" in the lock specification).
- `reader`: strict reading of a lockfile, and the refusals of unknown
  sources and transforms ("Reading a Lock, and Versioning" in the lock
  specification).
- `ids`: the canonical forms of selection IDs, and ID files ("Identifiers"
  in the lock specification).
- `toml_text`: TOML 1.0.0 text within its limits, read alike on every
  interpreter, for a recipe and for a registry ("General Rules" and
  "`licensing`" in the lock specification).
- `recipe`: the TOML recipe and its normalization ("Recipe Normalization" in
  the lock specification).
- `adapters`: the value types that a source adapter exchanges, and the
  checks of an adapter's declarations and of the plugins that claim a source
  ID (ADR 0031; "The `_id`", "Schema Description and the `schema_sha256`
  Digest", and "Sources and Pins" in the lock specification).
- `planning`: a run's plans checked against the ceilings and for a URL
  requested twice (ADR 0062), and the accounting of requested IDs into
  `select.ids` and `select.missing` ("`select`" in the lock specification).
- `manifest`: the retrieval manifest's rows, their canonical form, and their
  strict reader ("Canonical JSON" and "`context`" in the lock
  specification).
- `assembly`: a lock's `content`, `licensing`, and `context` from a run's
  results, and its bytes ("The Lock Document" in the lock specification).
- `urls`: pure HTTPS URL parsing, canonicalization, origin validation, and
  redaction, shared by the network edge, the engine, and the adapter contract
  suite (ADR 0032, ADR 0065, ADR 0092).
- `diffing`: two snapshots compared by their IDs, record set by record set,
  and record by record over two indexes ("Index, Roots, and the Record-Set
  Digest", "Record Sets", "`licensing`", and "Sensitivity" in the lock
  specification).

The package exports nothing: callers import from the module that defines a
name.
"""
