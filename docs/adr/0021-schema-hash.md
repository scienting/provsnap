# ADR 0021: The Schema Hash over a Canonical Description

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Each record set's `schema_sha256` is the SHA-256 of the RFC 8785 text of a schema description that provsnap owns, with its fields sorted by name, and not a hash of any library's schema bytes.
Each field gives its name, its type from a closed vocabulary, its nullability, whether it is hashed, and its role, with the attributes that role needs.
We chose this description because Arrow's IPC (interprocess communication) schema bytes are not canonical, as our prototypes showed, and because a short description that we define can be reviewed by hand and recomputed by anyone.

## Context and Problem Statement

Each record set in a lock carries `schema_sha256`, a hash of its schema.
The schema says which columns a record set has, their types, which of them are hashed, and what role each plays, so it decides what the record hashes mean ([ADR 0020](0020-record-hash-coverage.md)).
The schema travels with each table: tables are Parquet files written with `pyarrow`, whose schemas serialize as Arrow IPC bytes.

In the Arrow format a schema is "an ordered sequence of fields", and both the schema and each field carry `custom_metadata` ([Arrow columnar format](https://arrow.apache.org/docs/format/Columnar.html)).
That metadata is a FlatBuffers vector of key and value pairs, `custom_metadata: [ KeyValue ]`, not a map ([Arrow `Schema.fbs`](https://raw.githubusercontent.com/apache/arrow/main/format/Schema.fbs)).
FlatBuffers itself does not promise one encoding for one value: asked whether its encoding is deterministic, the FlatBuffers maintainer answered "It does not guarantee it, no" ([FlatBuffers mailing list](https://groups.google.com/g/flatbuffers/c/v2RkM3KB1Qw)).
We found no Arrow document that says its IPC schema bytes are canonical or that they are not; the inference from FlatBuffers is ours.

Prototypes on 2026-11-27 with `pyarrow` 18.1.0 and 26.0.1 tested those bytes as the input of the hash:

- For a five-field schema with metadata, the IPC bytes were identical on both versions, so drift between versions is not the reason to avoid them.
- Inserting the same field-metadata keys in another order changed the bytes, and `schema.equals(check_metadata=True)` still called the schemas equal.
  The `equals` method of `pyarrow` ignores metadata entirely by default (`check_metadata=False`), so even its own notion of equality is a choice ([`pyarrow.Schema`](https://arrow.apache.org/docs/python/generated/pyarrow.Schema.html)).
- `string` and `large_string` are one logical type and serialize differently ([ADR 0018](0018-canonical-json-and-number-domain.md)).
  Arrow defines them as variable-size binary "with 32-bit offsets" and "with 64-bit offsets" ([Arrow columnar format](https://arrow.apache.org/docs/format/Columnar.html)).
- A Parquet round trip turns `list<item: int32>` into `list<element: int32>`, so a hash of the type's text at lock time would not match the schema that `verify` reads back.
  `pyarrow` names a list's child `item` ([`pyarrow.list_`](https://arrow.apache.org/docs/python/generated/pyarrow.list_.html)); the Parquet format says the repeated group has "a single field named `element`" ([Parquet logical types](https://raw.githubusercontent.com/apache/parquet-format/master/LogicalTypes.md)), and pyarrow's writer follows Parquet by default ([`pyarrow.parquet.write_table`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html)).
- Field metadata comes back as `bytes`, and it is lost when a table is written with `store_schema=False`.
  With the default, `store_schema=True`, "the Arrow schema is serialized and stored in the Parquet file metadata (in the 'ARROW:schema' key)" ([`pyarrow.parquet.write_table`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html)).

The schema needs a description whose bytes depend only on its meaning.

## Decision Drivers

- Two schemas that mean the same thing must have one hash, whatever library wrote them and in whatever order.
- Every change that changes the meaning of a record hash, such as a column's type, nullability, `hashed` flag, or role, must change the schema hash.
- The hash must survive a Parquet round trip on every supported `pyarrow` version.
- A third party must be able to recompute the hash without `pyarrow`.
- The description must be short enough to review by hand.
- New roles must be possible without a new lock version.

## Prior Art and Market

Schema systems have met the same problem and answered it in different ways: Avro defines a canonical form in its specification, registries canonicalize on request, and the rest define none.

| System | How a schema is identified | Canonical form | What it leaves out |
| --- | --- | --- | --- |
| Apache Avro | A fingerprint of the Parsing Canonical Form: SHA-256, MD5, or the 64-bit Rabin `CRC-64-AVRO` ([Avro 1.12.0](https://avro.apache.org/docs/1.12.0/specification/)) | Yes, defined by the specification | Everything except "type, name, fields, symbols, items, values, size", so `doc`, `aliases`, `default`, and `logicalType` are stripped |
| Protocol Buffers | No content fingerprint; descriptors are themselves Protocol Buffers messages ([`descriptor.proto`](https://raw.githubusercontent.com/protocolbuffers/protobuf/main/src/google/protobuf/descriptor.proto)) | No: "Protobuf serialization is not (and cannot be) canonical" ([the Protocol Buffers documentation](https://protobuf.dev/programming-guides/serialization-not-canonical/)) | Not applicable |
| Apache Arrow | Schema equality in each library; IPC bytes in FlatBuffers | Not defined | Metadata, by default, in pyarrow's `equals` |
| JSON Schema 2020-12 | A URI: "The '$id' keyword identifies a schema resource with its canonical [RFC6596] URI" ([JSON Schema Core](https://json-schema.org/draft/2020-12/json-schema-core)) | We found no canonical serialization or fingerprint in the specification | Not applicable |
| Confluent Schema Registry | An integer ID, and "If the same schema is registered under a different subject, the same identifier is returned" ([Confluent API](https://docs.confluent.io/platform/current/schema-registry/develop/api.html)) | Optional normalization, "off by default", which follows Avro's form "except for the STRIP transformation" ([Confluent](https://docs.confluent.io/platform/current/schema-registry/fundamentals/serdes-develop/index.html)) | Nothing, when normalization is on |
| Apicurio Registry | "the SHA-256 hash of the content", optionally after canonicalization ([Apicurio API](https://raw.githubusercontent.com/Apicurio/apicurio-registry/main/common/src/main/resources/META-INF/openapi.json)) | Per artifact type: "removing extra whitespace, sorting object keys" | Docs, in its enhanced Avro canonicalizer |
| AWS Glue Schema Registry | "The schema definition is sent to the Schema Registry, canonicalized, and hashed" ([AWS Glue](https://docs.aws.amazon.com/glue/latest/webapi/API_GetSchemaByDefinition.html)) | Not published | Not published |
| Croissant 1.1, MLCommons' metadata format for machine learning datasets | Fields with a `dataType`, a `key` per record set, and `references` "the equivalent of a foreign key reference" ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)) | Not defined | Not applicable |
| provsnap | SHA-256 of the RFC 8785 text of our own description | Yes, by RFC 8785 and a sort by field name | The six provenance and license columns that are never hashed |

The lessons that carry over:

- A canonical form must keep everything that changes meaning.
  Avro's Parsing Canonical Form strips `logicalType`, because "A logical type is always serialized using its underlying Avro type" ([Avro 1.12.0](https://avro.apache.org/docs/1.12.0/specification/)).
  The open issue [`AVRO-1721`](https://issues.apache.org/jira/browse/AVRO-1721) shows a decimal written with one scale and read with another giving "the wrong value!", under one fingerprint, and [`AVRO-2258`](https://issues.apache.org/jira/browse/AVRO-2258) found fingerprints "insufficient because they exclude default and alias attributes".
  Confluent's normalization skips Avro's STRIP step "because it removes data from the docs, default, and alias fields" ([Confluent](https://docs.confluent.io/platform/current/schema-registry/fundamentals/serdes-develop/index.html)).
  Our description keeps the role and its attributes, such as `unit` and `method`, because two columns that differ only there are different measures.
- Implementations of one canonical form drift.
  [`AVRO-4004`](https://issues.apache.org/jira/browse/AVRO-4004) records that Avro's Rust implementation did not strip `logicalType`, which "results in different fingerprints for the same schema compared to other implementations", until a fix in 1.12.0 and 1.11.4.
  Known-answer vectors that pin the canonical bytes are how we guard against such drift ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Hash a description we define, not a wire format.
  Protocol Buffers' own guidance is that "when you need to fingerprint a message, we recommend writing out the fingerprinting function yourself naming all fields".
  The same guidance says that hashes of serialized messages "are fragile and not stable across time or space" ([the Protocol Buffers documentation](https://protobuf.dev/programming-guides/serialization-not-canonical/)).

Schema registries, of which the table lists the three we looked at, serve streaming systems and identify schemas inside one registry, and none of the three uses RFC 8785.
Apicurio's content hash can be recomputed from the exact stored text and not from the schema's meaning, since its canonicalization is optional and differs by artifact type.
Of the systems above, only Avro publishes a fingerprint of a canonical form that a third party can recompute from the schema alone.

Field order is where we differ from Avro.
Avro says that "reordering the fields of records clearly does change the meaning" ([Avro 1.12.0](https://avro.apache.org/docs/1.12.0/specification/)), because its binary encoding is positional, and Apicurio's enhanced Avro canonicalizer keeps field order for that reason ([Apicurio](https://raw.githubusercontent.com/Apicurio/apicurio-registry/main/schema-util/avro/src/main/java/io/apicurio/registry/avro/content/canon/EnhancedAvroContentCanonicalizer.java)).
Data Package Table Schema also makes order count: by default it requires the fields of a data file to match its schema "both in number and order" ([Table Schema `v2`](https://datapackage.org/standard/table-schema/)).
In provsnap, a record's hash is an RFC 8785 object keyed by column name, whose members RFC 8785 sorts ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785.txt), section 3.2.3).
Column order never enters a record hash for that reason, and it should not enter the schema hash either.

Both choices, roles in the hash and field order out of it, serve those who check a dataset's shape as well as its rows.
Two such readers are a benchmark organizer who must know that a `pIC50` column means the same thing in two submissions and a data publisher who exports a Croissant description and must say which field references which.

## Considered Options

1. The SHA-256 of the RFC 8785 text of a provsnap-owned description, fields sorted by name (chosen).
2. Hashing the Arrow IPC schema bytes.
3. Folding the schema into the data root.
4. Listing all nine provenance and license columns in every description.
5. Avro's Parsing Canonical Form, or a schema registry's identifier.

## Decision Outcome

We chose option 1.
It is the only option with all three of these properties.
It is independent of any library's wire format, it keeps every attribute that changes the meaning of a record hash, and a verifier can recompute it from the lock and the description alone.
It also lets a validator check the role rules, which no wire format does.

### Rules

- `schema_sha256` is the SHA-256 of the RFC 8785 text of a schema description that provsnap owns: an object `{"fields": [...]}` whose fields are sorted by name.
- Each field gives its `name`, `type`, `nullable`, `hashed`, and `role`.
  The type comes from the closed vocabulary of [ADR 0018](0018-canonical-json-and-number-domain.md).
- A role adds the attributes it needs:
    - A `property` column gives its `unit` and `method`, because two columns of one property, computed by different programs, are not the same measure.
    - A `ref` column names the record set it points to, in `ref_to`.
    - A date column names its basis, the upstream field it comes from, and whether that date is `exact` or a `lower_bound`.
    - A `sequence.digest` column names the column it digests and the column that holds the molecule type, in `digest_of` and `molecule_type_column` ([ADR 0022](0022-sequence-digest.md)).
- The description holds `_id`, `_public_on`, `_public_precision`, and every column the adapter defines, hashed or not.
  It leaves out the six provenance and license columns that are never hashed ([ADR 0020](0020-record-hash-coverage.md)).
- The description lets a validator check the role rules:
    - Exactly one column has the role `key`, and it is `_id`.
    - Exactly one column has the role `date.public`, and it is `_public_on`.
    - A `sequence.digest` column requires a sequence column and a molecule-type column beside it.
- Roles come from a closed vocabulary: `key`, `ref`, `molecule.smiles`, `molecule.inchi`, `molecule.inchikey`, `sequence.protein`, `sequence.nucleotide`, `sequence.polymer`, `sequence.digest`, `structure.file`, `date.public`, `date.deposited`, `date.modified`, `property`, and `taxon`.
  The vocabulary grows by decision record within lock version 1 ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- Tables are always written with `store_schema=True`, and `verify` fails with a typed error when the provsnap metadata is absent.

### Consequences

- Good: the hash is independent of any library's wire format and of the order of metadata keys.
  The order of fields does not enter it either, just as RFC 8785 ignores the order of object keys.
- Good: the description is short enough to review by hand.
- Good: changing a column's role, type, nullability, or `hashed` flag changes the schema hash.
- Good: `ref_to` gives the Croissant export the `references` mapping it needs ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
- Good: a new role, such as the `measurement` role planned for activity values with BindingDB in 0.2, needs a decision record and not a new lock version.
- Good: leaving the six never-hashed columns out keeps six constant entries out of every schema hash.
- Bad: provsnap must carry its description through every table it writes, in Parquet metadata, and a table written by another tool without it cannot be verified.
- Bad: the closed vocabularies mean that a source with a type or role we have not defined needs a decision record before it can be locked.
- Risk: a description that is coarser than the data, as Avro's canonical form is, would let two different schemas share a hash.
  We would notice through review of each new role and type, and the property test below, once written, fails if any listed attribute stops changing the hash.

### Confirmation

- `tests/unit/core/test_schema.py` checks the description: the five base members, the closed type and role vocabularies, the members each role requires, the grammar of names, and that a missing description is never guessed.
- `tests/property/test_core_records.py` checks that the order of fields never changes the schema hash.
- Known-answer vectors fix the schema hashes of sample record sets ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
  In `docs/spec/lock-v1-vectors.json` they include `schema-entries`, `schema-entries-field-order-ignored`, `schema-entries-hashed-flag-changed`, `schema-entries-nullable-changed`, `schema-entries-type-changed`, `schema-unknown-role-rejected`, `schema-second-key-rejected`, `schema-digest-without-sequence-rejected`, and `rec-schema-missing-rejected`.
- A property test is to check that changing a column's role, type, nullability, or `hashed` flag changes the schema hash, and that the hash survives a Parquet round trip on the current `pyarrow` and on its floor version.
  Changes of type, nullability, and the `hashed` flag are covered by the vectors above.
  No vector or test yet covers a change of role, and the round trip needs the table writer, which does not exist yet, so both land with it.

## Pros and Cons of the Options

### A Provsnap-Owned Description in RFC 8785

Hash the RFC 8785 text of `{"fields": [...]}`, sorted by name, with the five members and each role's attributes.

- Good, because its bytes depend only on its meaning, not on `pyarrow` or FlatBuffers.
- Good, because it keeps every attribute that changes a record hash's meaning, which Avro's form does not.
- Good, because a verifier needs only RFC 8785 and SHA-256.
- Bad, because we must define and maintain the vocabularies ourselves.
- Neutral, because it ignores field order, which is right for provsnap, where columns are matched by name, and would be wrong for a positional format like Avro.

### Hashing the Arrow IPC Schema Bytes

Serialize the Arrow schema and hash the bytes.

- Good, because it needs no code of ours.
- Bad, because the bytes are not canonical: the order of metadata keys changes them, and `string` and `large_string` are one logical type with different bytes.
- Bad, because a Parquet round trip renames a list's item field, so the bytes read back by `verify` differ from those written at lock time.
- Bad, because a verifier would need an Arrow library that writes exactly the same FlatBuffers layout, and FlatBuffers does not guarantee one ([FlatBuffers mailing list](https://groups.google.com/g/flatbuffers/c/v2RkM3KB1Qw)).

### Folding the Schema into the Data Root

Put the schema into the root that covers the records.

- Good, because the lock would carry one digest fewer.
- Bad, because the root would then change whenever a role is added, and the identity of the data would be lost.
- Neutral, because the record-set digest already binds the data root and the schema hash together where a combined key is needed ([ADR 0023](0023-record-set-root-merkle-tree.md)).

### Listing All Nine Provenance and License Columns

Give the six never-hashed columns a field in every description, with `hashed: false`; the other three of the nine are already described.

- Good, because every column of a stored table would be described.
- Bad, because six constant entries would then enter every schema hash.
- Bad, because the form of `_source`, `_release`, `_artifact`, and `_license_rule` is not yet fixed, and describing them would fix it in every hash.

### Avro's Parsing Canonical Form, or a Registry Identifier

Express the schema in Avro and hash its Parsing Canonical Form, or register it and use the registry's ID.

- Good, because Avro's form is published and has fingerprints, and registries are widely deployed in streaming systems.
- Bad, because the form strips `logicalType`, defaults, and every custom attribute, so roles, units, and methods would not enter the hash ([Avro 1.12.0](https://avro.apache.org/docs/1.12.0/specification/), [`AVRO-1721`](https://issues.apache.org/jira/browse/AVRO-1721)).
- Bad, because a registry ID is meaningful only inside one registry, and provsnap hosts nothing ([ADR 0003](0003-provsnap-hosts-nothing.md)).
- Bad, because the form keeps field order, which is not part of a provsnap record's meaning.

## Open Questions and Further Research

- Is the closed type vocabulary fine enough?
  It maps several Arrow types onto one name, such as every integer width onto one integer type ([ADR 0018](0018-canonical-json-and-number-domain.md)), which is right for hashing values; a new source with decimals, timestamps, or units of time would still need new names.
  Avro's experience shows that a vocabulary coarser than the data lets different schemas share a hash ([`AVRO-1721`](https://issues.apache.org/jira/browse/AVRO-1721), and the canonical output quoted in [`AVRO-4004`](https://issues.apache.org/jira/browse/AVRO-4004), where a `timestamp-micros` field and a plain `long` field have one canonical form).
  We would review each new source's types against the vocabulary in its adapter's decision record (research priority: medium).
- Should `unit` follow a controlled vocabulary such as the Unified Code for Units of Measure (UCUM) rather than free text?
  Two adapters that write `nM` and `nmol/L` for one unit would give two schema hashes for one measure.
  We would survey the units that PubChem, ChEMBL, and BindingDB publish before the `measurement` role is designed for 0.2 (research priority: medium).
- How does the description map to Croissant, which has no nullability property that we found, and whose `dataType` is an open set of URIs that may hold several values ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html))?
  The Croissant export must say what it loses in each direction; we would test it with `mlcroissant` validation when the export is built (research priority: medium).
- Could the description itself be published as a JSON Schema, so that other tools can validate it?
  JSON Schema identifies a schema by URI and defines no fingerprint ([JSON Schema Core](https://json-schema.org/draft/2020-12/json-schema-core)), so it would describe our description without replacing its hash (research priority: low).

## Related Decisions

- [ADR 0003](0003-provsnap-hosts-nothing.md): provsnap hosts nothing, so a registry ID is not an option.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the known-answer vectors that fix schema hashes.
- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON and the closed type vocabulary.
- [ADR 0020](0020-record-hash-coverage.md): the record hash, whose coverage the `hashed` flag sets.
- [ADR 0022](0022-sequence-digest.md): the sequence roles and the two pointers on the digest field.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set digest, which binds the schema hash to the roots.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): closed vocabularies grow within lock version 1.

## References

1. [Arrow Columnar Format](https://arrow.apache.org/docs/format/Columnar.html).
   Apache Arrow.
   Accessed 2026-11-28.
2. [Arrow `format/Schema.fbs`](https://raw.githubusercontent.com/apache/arrow/main/format/Schema.fbs).
   Apache Arrow, main branch.
   Accessed 2026-11-28.
3. [Is FlatBuffers encoding deterministic?](https://groups.google.com/g/flatbuffers/c/v2RkM3KB1Qw).
   FlatBuffers mailing list, 2017.
   Accessed 2026-11-28.
4. [pyarrow.Schema](https://arrow.apache.org/docs/python/generated/pyarrow.Schema.html).
   Apache Arrow, version 26.0.1 documentation.
   Accessed 2026-11-28.
5. [pyarrow.list_](https://arrow.apache.org/docs/python/generated/pyarrow.list_.html).
   Apache Arrow, version 26.0.1 documentation.
   Accessed 2026-11-28.
6. [Parquet Logical Type Definitions](https://raw.githubusercontent.com/apache/parquet-format/master/LogicalTypes.md).
   Apache Parquet, master branch.
   Accessed 2026-11-28.
7. [pyarrow.parquet.write_table](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.write_table.html).
   Apache Arrow, version 26.0.1 documentation.
   Accessed 2026-11-28.
8. [Apache Avro Specification](https://avro.apache.org/docs/1.12.0/specification/).
   Apache Avro, version 1.12.0.
   Accessed 2026-11-28.
9. [AVRO-1721: Should LogicalTypes introduce schema (in)compatibility and canonical parsing form changes?](https://issues.apache.org/jira/browse/AVRO-1721).
   Apache Avro issue tracker, open since 2015.
   Accessed 2026-11-28.
10. [AVRO-2258: Resolution Canonical Form](https://issues.apache.org/jira/browse/AVRO-2258).
    Apache Avro issue tracker, open.
    Accessed 2026-11-28.
11. [AVRO-4004: [Rust] Canonical form transformation does not strip the logicalType](https://issues.apache.org/jira/browse/AVRO-4004).
    Apache Avro issue tracker, fixed in 1.12.0 and 1.11.4.
    Accessed 2026-11-28.
12. [descriptor.proto](https://raw.githubusercontent.com/protocolbuffers/protobuf/main/src/google/protobuf/descriptor.proto).
    Protocol Buffers, main branch.
    Accessed 2026-11-28.
13. [Proto Serialization Is Not Canonical](https://protobuf.dev/programming-guides/serialization-not-canonical/).
    Protocol Buffers documentation, Google.
    Accessed 2026-11-28.
14. [JSON Schema: A Media Type for Describing JSON Documents](https://json-schema.org/draft/2020-12/json-schema-core).
    JSON Schema, draft 2020-12, 2022-06-16.
    Accessed 2026-11-28.
15. [Schema Registry API Reference](https://docs.confluent.io/platform/current/schema-registry/develop/api.html).
    Confluent.
    Accessed 2026-11-28.
16. [Formats, Serializers, and Deserializers: schema normalization](https://docs.confluent.io/platform/current/schema-registry/fundamentals/serdes-develop/index.html).
    Confluent.
    Accessed 2026-11-28.
17. [Apicurio Registry API v3 (OpenAPI definition)](https://raw.githubusercontent.com/Apicurio/apicurio-registry/main/common/src/main/resources/META-INF/openapi.json).
    Apicurio, API 3.4.x.
    Accessed 2026-11-28.
18. [EnhancedAvroContentCanonicalizer.java](https://raw.githubusercontent.com/Apicurio/apicurio-registry/main/schema-util/avro/src/main/java/io/apicurio/registry/avro/content/canon/EnhancedAvroContentCanonicalizer.java).
    Apicurio Registry, main branch.
    Accessed 2026-11-28.
19. [GetSchemaByDefinition](https://docs.aws.amazon.com/glue/latest/webapi/API_GetSchemaByDefinition.html).
    AWS Glue Web API Reference, Amazon Web Services.
    Accessed 2026-11-28.
20. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, 2026-01-29.
    Accessed 2026-11-28.
21. [Data Package Standard: Table Schema](https://datapackage.org/standard/table-schema/).
    Data Package, version 2.0.
    Accessed 2026-11-28.
22. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785.txt).
    A.
    Rundgren, B.
    Jordan, S.
    Erdtman, Informational, June 2020.
    Accessed 2026-11-28.
