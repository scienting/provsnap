# ADR 0020: What a Record's Hash Covers, and the `_id` Rules

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

A record's hash, `_record_sha256`, covers the record's `_id` and every column whose schema field says `hashed: true`, and nothing else.
The provenance and license columns `_source`, `_release`, `_artifact`, `_license`, and `_license_rule` are never hashed, and neither are convenience columns or columns that only one fetch path can supply.
The key, `_id`, is unique, ASCII, at most 255 bytes, built only from identifiers that upstream assigns, and a CURIE (compact URI) with a Bioregistry prefix where one exists.
A record hash that depends only on the record makes `diff` meaningful across releases and lets one record fetched in different batches hash the same.

## Context and Problem Statement

Each record carries a hash, `_record_sha256`, and a record set's data root is built from those hashes ([ADR 0023](0023-record-set-root-merkle-tree.md)).
Which columns the hash covers decides what `diff` can compare, and whether one record fetched twice hashes the same.
Beside its data, every record carries the provenance and license columns `_id`, `_source`, `_release`, `_public_on`, `_public_precision`, `_artifact`, `_license`, `_license_rule`, and `_record_sha256`.
Our review of the design on 2026-11-27 found:

- `_artifact` names the raw file a record was parsed from.
  For a batched API it depends on how IDs were grouped, and the batch size for PubChem is to be tuned ([ADR 0035](0035-pubchem-fetch-paths.md)).
- If `_release` were hashed, every record would differ between ChEMBL 36 and 37, and a `diff` across releases would compare two sets with nothing in common.
- `_source` repeats what the record set's name already says, and `_license` already enters a hash of its own.
- Arrow permits duplicate column names, and `to_pylist()` silently keeps the last, so a duplicated name drops a column from a hash.
  Arrow's Go implementation was changed to "Allow duplicate field names in schemas and nested types" because other implementations produce them ([ARROW-8028](https://issues.apache.org/jira/browse/ARROW-8028)), and pyarrow's `Schema.get_field_index` returns -1 when "there are several fields with the given name" ([`pyarrow.Schema`](https://arrow.apache.org/docs/python/generated/pyarrow.Schema.html)).
  The pyarrow documentation does not say what `to_pylist()` does with duplicates; the [pyarrow source](https://raw.githubusercontent.com/apache/arrow/main/python/pyarrow/table.pxi) builds one dictionary per row keyed by column name, which is consistent with our prototype.
- The design plan described `_id` only as "a CURIE where a registry prefix exists", with no rule for its uniqueness, its fallback, or its grammar.

One more case came from the PubChem fetch paths.
PubChem's bulk SD (structure-data) files carry two XLogP fields, `PUBCHEM_XLOGP3` and `PUBCHEM_XLOGP3_AA`, both described as computed by "the XLogP `v3.0` method" ([PubChem SD tags](https://ftp.ncbi.nlm.nih.gov/pubchem/specifications/pubchem_sdtags.txt)), while the PUG REST (Power User Gateway) property table offers a single `XLogP` ([PUG REST documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md)).
So the variant of a compound's XLogP is known on one path and unknown on the other.
Hashing that column would make the same compound hash differently depending on how it was fetched.

## Decision Drivers

- The same record, fetched in any batch, in any order, or through any supported path, must have one hash.
- A `diff` between two releases of a source must report changed records, not a total replacement.
- Every column that every fetch path supplies from the source must enter the record hash, so that no change to the source's data goes unnoticed.
- A change of license must be visible without looking like a change of data.
- The key must be stable across fetches and meaningful to a reader, so that two locks can be compared by identity.
- A malformed table, such as one with a duplicated column name, must fail, not hash silently.

## Prior Art and Market

Most of the tools in the table below agree on two points: identity comes from a key, and metadata about where data came from is kept apart from the hash of the data.

| Tool | What identifies a row | What enters the content hash | What stays out |
| --- | --- | --- | --- |
| Dolt | The primary key | Row data, in content-addressed Prolly-tree nodes | Commit metadata, which is "hashed with the content address of the database" in a separate commit hash ([DoltHub, 2024](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/)) |
| Dolt, tables with no key | A hash of the whole row | Row data | Nothing can be tracked as an update ([DoltHub, 2020](https://www.dolthub.com/blog/2020-12-21-keyless-tables/)) |
| reladiff (fork of data-diff) | A user-named key column | Checksums of key-range segments | Columns not selected for comparison ([reladiff](https://reladiff.readthedocs.io/en/latest/technical-explanation.html)) |
| Git | The path, in a tree | A blob holds "just the content", not the name of the file ([Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)) | Names and modes, which live in the tree |
| DVC | The path, in a `.dvc` file | "file hashes are calculated from file contents only" ([DVC documentation](https://doc.dvc.org/user-guide/project-structure/internal-files)) | Names and metadata |
| Apache Iceberg `v3` | Engine-assigned `_row_id` from file and position | Not hashed | Row lineage in reserved metadata columns ([Iceberg spec](https://raw.githubusercontent.com/apache/iceberg/main/format/spec.md)) |
| Delta Lake | Engine-assigned row IDs | Not hashed | Row tracking "in hidden metadata columns" ([Delta Lake](https://docs.delta.io/latest/delta-row-tracking.html)) |
| provsnap | `_id`, from upstream identifiers | `_id` and every `hashed: true` column | `_source`, `_release`, `_artifact`, `_license`, `_license_rule` |

Points that bear on our choices:

- Keys make diffs meaningful.
  In Dolt, "primary keys are used to produce modifications between rows across versions", and that a table with no key "only shows additions and deletions" ([Dolt primary keys](https://www.dolthub.com/docs/concepts/dolt/sql/primary-key)).
  For a table with no key, the row hash "is its storage key" ([DoltHub, 2021](https://www.dolthub.com/blog/2021-08-09-keyless-indexes/)), and an `UPDATE` becomes a delete and an insert ([DoltHub, 2020](https://www.dolthub.com/blog/2020-12-21-keyless-tables/)).
  That behavior is the cost of keying a record by its content, and it is why our `_id` is never a hash of the content.
- Diff tools need a unique key.
  The reladiff tool, the maintained fork of Datafold's `data-diff`, which was archived on May 17, 2024 ([the `datafold/data-diff` repository](https://github.com/datafold/data-diff)), splits a table into key ranges, checksums each segment, and recurses where checksums differ ([reladiff](https://reladiff.readthedocs.io/en/latest/technical-explanation.html)).
  It validates key uniqueness by default ([reladiff usage](https://reladiff.readthedocs.io/en/latest/how-to-use.html)).
- Position is not identity.
  Iceberg assigns `_row_id` from "the `first_row_id` from its containing data file plus the row position in that data file" ([Iceberg spec](https://raw.githubusercontent.com/apache/iceberg/main/format/spec.md)), which is stable inside one table and unstable across two independent fetches.
  The `hash_pandas_object` function of pandas can include the index, so "the same value at a different index position will produce a different hash" ([pandas](https://pandas.pydata.org/docs/reference/api/pandas.util.hash_pandas_object.html)).
  We rule out row position in `_id` for that reason.
- Data standards declare keys.
  Frictionless Table Schema defines a primary key as fields that uniquely identify each row and that cannot be null ([Table Schema](https://specs.frictionlessdata.io/table-schema/)), and Croissant's `key` names "One or more fields whose values uniquely identify each record in the `RecordSet`" ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
  Frictionless says only that field names "SHOULD" be unique, compared without case, so duplicate names can occur in conforming files, as they can in Arrow.
- CURIE syntax and Bioregistry.
  Bioregistry is "an open source, community curated registry, meta-registry, and compact identifier resolver" ([Bioregistry](https://bioregistry.io/)), and a CURIE has the form `prefix:reference` ([W3C CURIE Syntax 1.0](https://www.w3.org/TR/curie/), a Working Group Note).
  The CURIE grammar allows a reference to be an IRI (Internationalized Resource Identifier), so non-ASCII text is valid there; our ASCII rule is stricter.
- Extended PDB IDs.
  The Worldwide Protein Data Bank (wwPDB) extends four-character Protein Data Bank (PDB) IDs by "adding prefixing `pdb_0000` to the IDs", for twelve characters in all ([wwPDB FAQ](https://www.wwpdb.org/documentation/pdb-id-extension-faq)).
  PDBe adds that "new entries will only receive extended PDB IDs" once four-character IDs are fully assigned ([PDBe news, 2025](https://www.ebi.ac.uk/pdbe/news/transitioning-pdbxmmcif-and-extended-pdb-ids)).
  That is why our example `_id` is `pdb:pdb_00006oav` rather than `pdb:6oav`.
  Bioregistry's `pdb` record still gives the pattern `^[0-9][A-Za-z0-9]{3}$` and the example `2gc4`, and its resolver adds the `pdb_0000` prefix itself ([the Bioregistry `pdb` record](https://bioregistry.io/registry/pdb)).
- Data identity is separate from provenance.
  Dolt keeps a hash of the data that ignores commit metadata: `dolt_hashof_db()` "returns the hash of a database root, ignoring commit metadata" ([DoltHub, 2024](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/)).
  Git and DVC do the same for file names.
  Our unhashed provenance columns follow the same pattern, at the level of a record.
- Null handling must be fixed.
  The `generate_surrogate_key` macro of dbt replaced an earlier macro that "treated nulls and blanks strings the same" ([dbt-utils](https://github.com/dbt-labs/dbt-utils)).
  We write every hashed column, with `null` for a null, so absent and null are one value and the rule is explicit.

The users we have in mind for record-level hashing are those who compare two locks.
One is a model developer who checks that a test set does not overlap a training set; another is a reviewer who checks that a dataset changed only where a release says it did.
Of the tools above, DVC hashes whole files and Dolt reports modifications only for tables with a primary key.
Neither knows which columns of a biomedical record are data and which are provenance, so a file-hashing tool reports each file whose bytes changed in a new ChEMBL release, without saying which records changed.

## Considered Options

1. Hash `_id` plus every column whose schema field says `hashed: true`, with provenance, license, convenience, and single-path columns unhashed (chosen).
2. Hashing every column.
3. Two hashes per record, one for data and one for provenance.
4. Keying each record by a hash of its content, as Dolt does for tables with no key.

## Decision Outcome

We chose option 1.
It is the simplest option under which a record's hash depends on the record alone: not on its release, its batch, its fetch path, or its license.
That independence makes `diff` across releases meaningful and keeps one record fetched two ways at one hash.
The schema hash ([ADR 0021](0021-schema-hash.md)) records which columns are hashed.

### Rules

- `_record_sha256` is the SHA-256 of the RFC 8785 text of one JSON object.
  The object has a member for `_id` and one for every column whose schema field says `hashed: true` ([ADR 0021](0021-schema-hash.md)).
  Each key is a column name, and each value is mapped by its column's declared type ([ADR 0018](0018-canonical-json-and-number-domain.md)).
- Every hashed column is always a member, and a null is written as `null`, so absent and null are not distinguished.
- `_public_on` and `_public_precision` are always hashed, because both come from the source's data.
- `_source`, `_release`, `_artifact`, `_license`, `_license_rule`, and `_record_sha256` are never hashed.
  They are unhashed by rule and stay out of the schema description, so no adapter can make one of them hashed.
  `_license` enters the license root instead ([ADR 0023](0023-record-set-root-merkle-tree.md)).
- A convenience column, such as a number provsnap parses from source text, is `hashed: false`.
  A value parsed from PubChem annotation text is instead the output of a derivation, in a record set of its own ([ADR 0027](0027-derivation-records.md)).
- A column that only one fetch path can supply is `hashed: false`.
  An example is the XLogP variant, which the PubChem bulk files name and the PubChem API does not.
  The `property` role's `method` for XLogP says "XLogP3 or XLogP3-AA, variant not stated by PUG-REST".
- Column names match `[a-z_][a-z0-9_]*` and are unique within a record set.
- `_id` follows four rules:
    - It is unique within its record set, ASCII, and at most 255 bytes long.
    - It is built only from identifiers that upstream assigns, never from row position or a hash of the content.
    - It is a CURIE with a Bioregistry prefix where one exists, as in `pdb:pdb_00006oav`.
      Where none exists, its form is `<source>.<record set in the singular>:<local ID>`.
    - Each adapter's work starts with a short decision record that gives the `_id` template of each of its record sets.

### Consequences

- Good: a record's hash does not depend on its release, its batch, its fetch path, or its license.
- Good: a `diff` across two releases of ChEMBL reports the records that changed, and a change of license shows in the license root without touching the data root.
- Good: no column can silently drop out of a hash, because a duplicated name is rejected.
- Bad: no digest in the lock covers `_source`, `_release`, `_artifact`, or `_license_rule`, whose exact form is not yet fixed.
- Bad: a convenience or single-path column can change without changing any hash, so a user who relies on such a column cannot detect drift in it from the lock.
- Risk: an adapter could mark a column `hashed: false` that carries real data, and the hash would no longer cover it.
  The flag is in the schema hash, so the choice is visible, and each adapter's decision record and review are where we would notice.
- Risk: an `_id` template that depends on something other than upstream identifiers, such as a batch, would break batch independence; the shuffled-batch test below is designed to catch it.

### Confirmation

- Property tests check that changing any hashed field changes the record hash, and that changing an unhashed column does not.
  They are in `tests/property/test_core_records.py`, beside the known-answer vectors `rec-compound`, `rec-compound-hashed-changed`, `rec-compound-unhashed-changed`, and `rec-compound-nulls` in `docs/spec/lock-v1-vectors.json`.
- A schema test rejects a duplicated column name.
  It is in `tests/unit/core/test_schema.py`, with the vectors `schema-duplicate-name-rejected` and `schema-license-column-described-rejected`.
- The `_id` grammar is checked by the vectors `rec-id-non-ascii-rejected` and `rec-id-too-long-rejected`.
- A fixture adapter fed the same records in shuffled batches of different sizes must give one root.
  The order half of this is checked now, by `root-data-5-rows-shuffled` and `tests/property/test_core_roots.py`; the batch half needs the engine and arrives with it.
- PubChem compounds locked through the bulk files and through the API must give identical record roots, and a contract test across the two paths enforces it.
  That test arrives with the PubChem adapter.
- Each adapter's `_id` decision record is checked at review when the adapter's work starts.

## Pros and Cons of the Options

### Hash `_id` and the Columns Marked `hashed: true`

The schema marks each column as hashed or not; provenance and license columns are unhashed by rule.

- Good, because the hash depends on the record alone, which makes `diff` meaningful and the hash independent of batch and path.
- Good, because the `hashed` flag is itself in the schema hash, so the coverage of every record hash is recorded in the lock.
- Good, because it follows the separation of data identity and provenance that Dolt, Git, and DVC use ([DoltHub, 2024](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/), [Pro Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects), [DVC documentation](https://doc.dvc.org/user-guide/project-structure/internal-files)).
- Bad, because four provenance columns are covered by no digest.
- Neutral, because each adapter must choose its flags well, which puts weight on its decision record.

### Hashing Every Column

Every column, provenance included, enters the record hash.

- Good, because it is simple and covers everything.
- Bad, because it breaks `diff` across releases: with `_release` hashed, every record differs between ChEMBL 36 and 37.
- Bad, because it makes a record's hash depend on its batch, through `_artifact`, and on its fetch path, through columns like the XLogP variant.

### Two Hashes Per Record

One hash covers the data and a second covers the provenance columns.

- Good, because provenance would then be covered by a digest.
- Bad, because no planned feature reads the second hash, and every record would carry it.
- Neutral, because the form of the provenance columns is not yet fixed, so the second hash could not be defined today.

### Keying Records by a Hash of Their Content

Each record's key is a hash of its own data, as in Dolt's tables with no key ([DoltHub, 2021](https://www.dolthub.com/blog/2021-08-09-keyless-indexes/)).

- Good, because no source needs a stable identifier.
- Bad, because a changed record becomes a removal and an addition, so `diff` cannot report a modification, as Dolt documents for its tables with no key ([Dolt primary keys](https://www.dolthub.com/docs/concepts/dolt/sql/primary-key)).
- Bad, because two locks could not be compared by the identifiers that users and papers cite.

## Open Questions and Further Research

- Bioregistry's `pdb` pattern, `^[0-9][A-Za-z0-9]{3}$`, does not match the local part of `pdb:pdb_00006oav`, and its example is the four-character `2gc4` ([the Bioregistry `pdb` record](https://bioregistry.io/registry/pdb)).
  Our rule calls for a CURIE with a Bioregistry prefix, and our example uses the extended PDB ID, which the wwPDB says will be the only form for new entries once four-character IDs run out ([PDBe news, 2025](https://www.ebi.ac.uk/pdbe/news/transitioning-pdbxmmcif-and-extended-pdb-ids)).
  So the example uses the registry's prefix with a local part the registry does not yet accept.
  We would settle this in the PDB adapter's `_id` decision record, and could propose the extended pattern to Bioregistry (research priority: medium).
- Extended PDB IDs are "case insensitive" ([PDBe news, 2025](https://www.ebi.ac.uk/pdbe/news/transitioning-pdbxmmcif-and-extended-pdb-ids)), and the PDBx/mmCIF dictionary pattern is lowercase, `pdb_[a-z0-9]{8}` ([wwPDB FAQ](https://www.wwpdb.org/documentation/pdb-id-extension-faq)).
  Our `_id` is compared by bytes, so the PDB adapter must fix one case, and its decision record should say which (research priority: low).
- Croissant's own worked example uses a hash as a record set's `key`, a hash that was computed upstream ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
  Our rule forbids a hash of the content as `_id`; it does not forbid an identifier that upstream assigns and that happens to be a hash.
  An adapter's decision record should say so where a source's identifiers are hashes (research priority: low).
- What form `_source`, `_release`, `_artifact`, and `_license_rule` take is open, and no digest covers them.
  A PubChem compound is joined from two files, so one `_artifact` value may not be enough.
  We would decide this in the store's specification (research priority: medium).
- Which other columns in PubChem, the PDB, and ChEMBL differ between fetch paths, as the XLogP variant does?
  A field-by-field comparison of each source's bulk files and API responses for a fixed sample of records would find them before each adapter is written (research priority: high).
- PubChem's documentation does not explain what the `AA` in `PUBCHEM_XLOGP3_AA` denotes; the SD tags file describes both fields with the same words, and the glossary says only that PubChem has used version 3 of the algorithm since 2009 ([PubChem glossary](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/glossary.md)).
  The `method` text for XLogP is accurate as it stands; the PubChem adapter's documentation would still be better with a cited definition (research priority: low).

## Related Decisions

- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON and the value mapping each hashed column passes through.
- [ADR 0019](0019-unicode-without-normalization.md): strings are hashed as received, and `_id` values are ASCII.
- [ADR 0021](0021-schema-hash.md): the schema description that holds the `hashed` flag.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the data root built from record hashes, and the license root that covers `_license`.
- [ADR 0025](0025-date-window-semantics.md): the meaning of `_public_on` and `_public_precision`.
- [ADR 0027](0027-derivation-records.md): derivations, which hold values parsed from source text.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the adapters that supply records and their `_id` templates.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem fetch paths, batch sizes, and the XLogP variant.

## References

1. [ARROW-8028: [Go] Allow duplicate field names in schemas and nested types](https://issues.apache.org/jira/browse/ARROW-8028).
   Apache Arrow issue tracker, resolved 2020.
   Accessed 2026-11-28.
2. [pyarrow.Schema](https://arrow.apache.org/docs/python/generated/pyarrow.Schema.html).
   Apache Arrow, version 26.0.1 documentation.
   Accessed 2026-11-28.
3. [pyarrow `table.pxi` source](https://raw.githubusercontent.com/apache/arrow/main/python/pyarrow/table.pxi).
   Apache Arrow, main branch.
   Accessed 2026-11-28.
4. [PubChem SD File Formatted Data](https://ftp.ncbi.nlm.nih.gov/pubchem/specifications/pubchem_sdtags.txt).
   NCBI PubChem, version 2.0.1.
   Accessed 2026-11-28.
5. [PUG REST documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md).
   NCBI PubChem, updated 2026-09-15.
   Accessed 2026-11-28.
6. [PubChem Glossary](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/glossary.md).
   NCBI PubChem, updated 2026-11-16.
   Accessed 2026-11-28.
7. [What's up with all these Hashes?](https://www.dolthub.com/blog/2024-11-11-dolt-hashes/).
   Tim Sehn, DoltHub, 2024-11-11.
   Accessed 2026-11-28.
8. [Keyless Tables in Dolt](https://www.dolthub.com/blog/2020-12-21-keyless-tables/).
   Andy Arthur, DoltHub, 2020-12-21.
   Accessed 2026-11-28.
9. [Indexing Keyless Tables](https://www.dolthub.com/blog/2021-08-09-keyless-indexes/).
   Max Hoffman, DoltHub, 2021-08-09.
   Accessed 2026-11-28.
10. [Primary Keys](https://www.dolthub.com/docs/concepts/dolt/sql/primary-key).
    Dolt documentation, DoltHub.
    Accessed 2026-11-28.
11. [datafold/data-diff](https://github.com/datafold/data-diff).
    Datafold, archived 2024-05-17.
    Accessed 2026-11-28.
12. [Reladiff: Technical explanation](https://reladiff.readthedocs.io/en/latest/technical-explanation.html).
    Reladiff documentation.
    Accessed 2026-11-28.
13. [Reladiff: How to use](https://reladiff.readthedocs.io/en/latest/how-to-use.html).
    Reladiff documentation.
    Accessed 2026-11-28.
14. [Pro Git, 10.2 Git Internals: Git Objects](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects).
    Scott Chacon and Ben Straub, second edition.
    Accessed 2026-11-28.
15. [Internal Directories and Files](https://doc.dvc.org/user-guide/project-structure/internal-files).
    DVC User Guide, Iterative.
    Accessed 2026-11-28.
16. [Apache Iceberg Table Spec](https://raw.githubusercontent.com/apache/iceberg/main/format/spec.md).
    Apache Iceberg, main branch.
    Accessed 2026-11-28.
17. [Use row tracking for Delta tables](https://docs.delta.io/latest/delta-row-tracking.html).
    Delta Lake documentation.
    Accessed 2026-11-28.
18. [pandas.util.hash_pandas_object](https://pandas.pydata.org/docs/reference/api/pandas.util.hash_pandas_object.html).
    pandas, version 3.1.1 documentation.
    Accessed 2026-11-28.
19. [dbt-utils README: generate_surrogate_key](https://github.com/dbt-labs/dbt-utils).
    dbt Labs.
    Accessed 2026-11-28.
20. [Table Schema](https://specs.frictionlessdata.io/table-schema/).
    Frictionless Standards, version 1, updated 2021-10-05.
    Accessed 2026-11-28.
21. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, 2026-01-29.
    Accessed 2026-11-28.
22. [Bioregistry](https://bioregistry.io/).
    Bioregistry.
    Accessed 2026-11-28.
23. [PDB Structure (pdb) in the Bioregistry](https://bioregistry.io/registry/pdb).
    Bioregistry.
    Accessed 2026-11-28.
24. [CURIE Syntax 1.0](https://www.w3.org/TR/curie/).
    W3C Working Group Note, 2010-12-16.
    Accessed 2026-11-28.
25. [PDB ID Extension FAQ](https://www.wwpdb.org/documentation/pdb-id-extension-faq).
    Worldwide Protein Data Bank.
    Accessed 2026-11-28.
26. [Transitioning to PDBx/mmCIF and Extended PDB IDs](https://www.ebi.ac.uk/pdbe/news/transitioning-pdbxmmcif-and-extended-pdb-ids).
    PDBe, EMBL-EBI, 2025-07-16.
    Accessed 2026-11-28.
