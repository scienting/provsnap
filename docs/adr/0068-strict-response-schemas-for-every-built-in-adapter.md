# ADR 0068: Every Built-in Adapter Validates Each Response Against a Strict Schema

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

Each source adapter that ships with provsnap checks every response it reads against a strict schema.
Under that schema, a key that the schema does not name, or a required key that the response lacks, is a typed error and never a silent null.
[ADR 0035](0035-pubchem-fetch-paths.md) set that rule for PubChem; this record extends it to every built-in adapter, beginning with the RCSB PDB's, while ChEMBL's query output already meets it through the declared column types of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md).
We chose this because a provider that renames or drops a key would otherwise leave a column silently empty or wrong, and provsnap would hash that column into a lock that then verifies as if nothing had happened.

## Context and Problem Statement

A source adapter turns a provider's responses into records, and provsnap hashes those records into the snapshot ID ([ADR 0020](0020-record-hash-coverage.md)).
Once a value is hashed, every later check confirms it: a lock built from a column that should have held values but holds nulls is self-consistent, and `verify` confirms it.
So the point where a response becomes records is the last place where a change in a provider's response can be caught before it becomes data.

Providers do change their responses.
In our probe of 2026-11-27, PubChem's PUG-REST answered a request for the properties `CanonicalSMILES` and `IsomericSMILES` with keys named `ConnectivitySMILES` and `SMILES` ([ADR 0035](0035-pubchem-fetch-paths.md)).
Tools that read leniently went quiet rather than failing.
The property lookup of PubChemPy returns nothing when no property matches, and its `canonical_smiles` and `isomeric_smiles` now survive as deprecated names for `connectivity_smiles` and `smiles` ([PubChemPy `pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/master/pubchempy.py)).
Release 0.6.1 of MSMetaEnhancer, of 2026-10-22, had to "Parse the renamed PubChem SMILES labels `Absolute` and `Connectivity` (formerly `Isomeric` and `Canonical`)", "so `isomeric_smiles` and `canonical_smiles` are retrieved again" ([MSMetaEnhancer changelog](https://msmetaenhancer.readthedocs.io/en/latest/CHANGELOG.html)).

The common defaults are lenient.
In JSON Schema, "By default any additional properties are allowed", and "By default, the properties defined by the `properties` keyword are not required" ([JSON Schema, object](https://json-schema.org/understanding-json-schema/reference/object)).
In `pydantic`, a model's `extra` setting ignores unknown keys by default, while `forbid` means that "a `ValidationError` will be raised" ([pydantic configuration](https://pydantic.dev/docs/validation/latest/api/pydantic/config/)); provsnap's own models use `forbid` ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).

A response can also say less than it seems to.
PubChem answers a batch that names a compound ID it does not have with HTTP 200 and a bare object for that ID, which [ADR 0035](0035-pubchem-fetch-paths.md) lists as missing rather than as data.
GraphQL, which the RCSB Data API speaks, allows "both a partial response as well as any field errors" in one response, and a field that raised an error "is handled as though the field returned null" ([GraphQL specification, October 2021](https://spec.graphql.org/October2021/)).
A lenient reader would hash such a null as if the provider had served it as a value.

The built-in adapters stand in different places today.
[ADR 0035](0035-pubchem-fetch-paths.md) requires every PubChem response to be checked against a strict schema, in which an unknown or missing key is a typed error, never a null, and requires contract tests that replay the renamed keys.
[ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md) has each ChEMBL query declare the type of every output column, and makes a value that does not fit its declared type a typed error.
No record says how the RCSB PDB adapter, which arrives in M3b ([ADR 0052](0052-milestones-with-local-exit-criteria.md)), reads its responses.
The RCSB Data API publishes a JSON Schema for each kind of object, such as entries and polymer entities, under `/rest/v1/schema/` ([RCSB PDB Data API](https://data.rcsb.org/)).
In the part of its entry schema that we read, nested objects such as `cell` set `additionalProperties` to false ([RCSB entry schema](https://data.rcsb.org/rest/v1/schema/entry)).

So the question this record answers is how strictly the adapters that ship with provsnap read their providers' responses.

## Decision Drivers

- A change in a provider's response shape stops the run with a typed error before any record is hashed.
- A hashed column never holds a null that the provider did not serve as a value.
- One rule covers every built-in adapter, so a reader of a lock knows how each source was read.
- The rule can be checked by replaying recorded responses, with no live request.
- The cost of a harmless change upstream, such as a new key, is bounded and visible.
- The rule fits the strict reading that provsnap already applies to recipes, locks, and its own models.

## Prior Art and Market

Two traditions answer this question in opposite ways.

- **The tolerant reader.**
  Martin Fowler's Tolerant Reader asks a consumer to "be as tolerant as possible when reading data from a service" and to "only take the elements you need, ignore anything you don't", in the spirit of Postel's law ([Fowler, Tolerant Reader, 2011](https://martinfowler.com/bliki/TolerantReader.html)).
  Protocol Buffers builds tolerance into the format: `proto3` messages "preserve unknown fields and include them during parsing and in the serialized output", so that an old program can read a new program's messages ([Protocol Buffers, `proto3` guide](https://protobuf.dev/programming-guides/proto3/)).
- **The strict reader.**
  RFC 9413, of June 2023, from the Internet Architecture Board, notes that the robustness principle "has been interpreted in a variety of ways" ([RFC 9413](https://www.rfc-editor.org/rfc/rfc9413.html)).
  It adds that while some readings help, "others can negatively affect interoperability over time", and that a flaw a reader tolerates can become entrenched as the standard in practice.
  JSON Schema and `pydantic` offer strictness as an option, through `additionalProperties: false`, `required`, and `extra='forbid'`, and the RCSB uses `additionalProperties: false` on objects in its own published schemas.

In the domain, PubChemPy and MSMetaEnhancer read PubChem leniently, and both changed their code to follow PubChem's renaming of its SMILES properties.
The changelog of MSMetaEnhancer says that until it did, the two SMILES values were not retrieved.

| Approach | An unknown key | A missing key | Example |
| --- | --- | --- | --- |
| Tolerant reader | Ignored | Read as absent | Fowler's pattern; the property lookup of PubChemPy |
| Protocol Buffers, `proto3` | Kept as an unknown field | The field's default value | Protocol Buffers |
| JSON Schema, by default | Allowed | Allowed, unless listed in `required` | JSON Schema |
| `pydantic`, by default | Ignored | An error, unless the field has a default | `pydantic` |
| Provsnap's built-in adapters | A typed error | A typed error | This record, and [ADR 0035](0035-pubchem-fetch-paths.md) for PubChem |

A tolerant reader suits a service that must keep running through a partner's change.
Provsnap's product is a record of exactly what was read, so a run that stops is a smaller harm than a lock that hashes a silent gap.
The people who care are those who reuse a dataset built from these sources, such as a group that trains a model on PubChem properties.
They cannot see from the data that a column went empty when the provider renamed a key.

## Considered Options

1. A strict schema for every response of every built-in adapter (chosen).
2. A strict schema for PubChem only, as [ADR 0035](0035-pubchem-fetch-paths.md) set it, and each other adapter reading as it sees fit.
3. Unknown keys ignored, and only missing required keys treated as errors.
4. Unknown keys reported as warnings in the run journal, and missing required keys treated as errors.

## Decision Outcome

We chose option 1.
It is the only option under which a renamed key stops every built-in adapter's run before any record is hashed.
A rename adds a key that the schema does not name, whether or not the key it replaced was required.
Options 3 and 4 would catch a rename only when the old key was required, and would let a new key that replaced an optional one pass unseen, as the SMILES properties did for the tools above.
Option 2 would leave the RCSB PDB, the first adapter to be built, to its own judgment, and a reader of a lock could not tell how strictly each source was read.
The cost is that a harmless addition upstream also stops a run until provsnap's schema is updated; we accept that cost, because the failure is loud, names the key, and changes no lock.

### Rules

- Every built-in adapter validates each response it reads against a strict schema.
- Under that schema, a key that the schema does not name is a typed error, and so is a key that the schema requires and the response lacks; neither becomes a null.
- The PubChem rule of [ADR 0035](0035-pubchem-fetch-paths.md) is one instance of this rule.
- ChEMBL's query output meets this rule through the declared column types of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md), under which a value that does not fit its declared type is a typed error.
- The RCSB PDB adapter follows this rule from its first milestone, M3b, and the PubChem adapter from its milestones, M4a and M4b ([ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md)).
- Each built-in adapter's contract tests replay recorded responses in which a key was renamed, and expect the typed error.

### Consequences

- Good: a provider's rename fails the run with an error that names the key, instead of producing a lock that hashes nulls.
- Good: every built-in source is read the same way, so the strictness of a lock's reading does not depend on its source.
- Good: the error's exit code follows the origin rule of [ADR 0013](0013-exit-codes-and-error-model.md), under which a response that fails to parse is an upstream failure, exit 6, for bytes fetched in the current run.
- Bad: a harmless addition by a provider, such as a new key in a response, stops every run of that adapter until a release of provsnap updates the schema.
- Bad: each endpoint of each adapter needs a schema written and kept current, and a provider that changes often costs a release each time.
- Neutral: a strict schema has to name every shape a response may take, including the bare object that PubChem returns for an ID it lacks, which [ADR 0035](0035-pubchem-fetch-paths.md) lists as missing rather than as an error.
- Risk: a provider that changes what a value means while keeping its key and type passes the schema.
  The cross-path tests of [ADR 0035](0035-pubchem-fetch-paths.md) and drift detection on rebuild ([ADR 0026](0026-as-of-tiers.md)) catch some such changes, and a schema catches none.
- Risk: a schema wrong in a way that the recorded responses do not exercise would reject a valid response or accept an invalid one.
  We would notice the first as a failed run, and the second only through a recorded response that shows it.

### Confirmation

- Nothing checks this rule yet: no adapter exists on `dev`.
- The RCSB PDB adapter's contract tests, in M3b, replay recorded responses with a renamed key and expect a typed error.
- The PubChem adapter's contract tests replay the renamed SMILES keys, the bare object for a missing ID, and the 400 answer for an invalid ID, as [ADR 0035](0035-pubchem-fetch-paths.md) lists.
- The ChEMBL adapter's tests of declared types arrive with that adapter, as [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md) sets out.
- The shared contract suite of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) holds every adapter to the protocol; this rule binds the built-in adapters, and the suite does not yet check it for third-party ones.

## Pros and Cons of the Options

### A Strict Schema for Every Built-in Adapter

Every response of every built-in adapter is checked against a schema that rejects unknown and missing keys.

- Good, because a rename stops the run before any record is hashed.
- Good, because one rule covers every built-in source.
- Bad, because a harmless addition upstream also stops the run until a release.
- Bad, because every endpoint needs a schema kept current.

### A Strict Schema for PubChem Only

PubChem keeps the rule of [ADR 0035](0035-pubchem-fetch-paths.md), and the other adapters choose their own reading.

- Good, because the RCSB PDB adapter could ride through additions to its responses.
- Bad, because a reader of a lock could not tell how strictly each source was read.
- Bad, because a GraphQL response with a field error could put a null into a hashed column.

### Unknown Keys Ignored

Missing required keys are errors, and unknown keys are ignored, as a tolerant reader does.

- Good, because additions upstream never stop a run.
- Bad, because a key renamed from an optional field would leave that field null without any error.

### Unknown Keys as Warnings

Missing required keys are errors, and unknown keys are written to the run journal as warnings.

- Good, because additions upstream never stop a run, and leave a trace.
- Bad, because a warning in a journal that nobody reads changes nothing, and the lock would still hash the gap of a renamed optional field.

## Open Questions and Further Research

- What does a strict schema mean for a response that provsnap keeps as served and parses as a file, such as a structure file in mmCIF format from the RCSB PDB, an SDF chunk, or PubChem's bulk bioactivity file?
  The bounds on the bulk SDF parser are a rule of their own ([ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md)), and each adapter's milestone would settle the rest (research priority: medium).
- How does a schema treat a null that the provider's own schema allows, and a GraphQL response that carries an `errors` entry?
  The RCSB PDB leaves some fields null for older entries ([ADR 0059](0059-one-source-filter-for-every-source.md)), so the RCSB PDB adapter's milestone must tell a null that the provider served as a value from one that stands for an error (research priority: medium).
- How does a user get past a harmless addition upstream before a release updates the schema?
  No setting relaxes the rule, and whether one should, and how a lock would record its use, are open (research priority: medium).
- How is a schema expressed and checked, given the rule of [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md) that `pydantic` never runs once per row, when one PubChem page holds 1,000 annotations?
  A benchmark of a strict model against a lighter validator on recorded pages would tell us (research priority: low).
- Should the contract suite of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) require the same of third-party adapters, and should the fixture adapter of M3a, which reads local files rather than responses, follow it (research priority: low)?

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record extends the PubChem rule of ADR 0035 to every built-in adapter without editing it.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict models of provsnap's own data, and the rule against running `pydantic` once per row.
- [ADR 0013](0013-exit-codes-and-error-model.md): the origin rule that sets the exit code of a schema error.
- [ADR 0020](0020-record-hash-coverage.md): what a record's hash covers, which a silent null would enter.
- [ADR 0026](0026-as-of-tiers.md): drift on rebuild, which catches some changes a schema cannot.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the adapter protocol and its shared contract suite.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem rule that this record extends.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the declared column types through which ChEMBL's output meets the rule.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): M3b, where the RCSB PDB adapter first applies the rule.
- [ADR 0057](0057-pubchem-bioactivities.md): the PubChem bioactivity responses, which the PubChem rule covers.
- [ADR 0059](0059-one-source-filter-for-every-source.md): the RCSB PDB's null fields on older entries.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): the PubChem milestones, M4a and M4b.

## References

1. [`pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/master/pubchempy.py).
   Matt Swain, PubChemPy, master branch.
   Accessed 2026-11-30.
2. [Changelog](https://msmetaenhancer.readthedocs.io/en/latest/CHANGELOG.html).
   MSMetaEnhancer documentation, entry 0.6.1 of 2026-10-22.
   Accessed 2026-11-30.
3. [object](https://json-schema.org/understanding-json-schema/reference/object).
   JSON Schema, Understanding JSON Schema.
   Accessed 2026-11-30.
4. [Configuration](https://pydantic.dev/docs/validation/latest/api/pydantic/config/).
   Pydantic, validation documentation.
   Accessed 2026-11-30.
5. [GraphQL specification, October 2021 edition](https://spec.graphql.org/October2021/), sections "Handling Field Errors" and "Response".
   GraphQL Foundation.
   Accessed 2026-11-30.
6. [RCSB PDB Data API](https://data.rcsb.org/).
   RCSB PDB.
   Accessed 2026-11-30.
7. [Entry schema](https://data.rcsb.org/rest/v1/schema/entry).
   RCSB PDB Data API, as served on 2026-11-30.
   Accessed 2026-11-30.
8. [Tolerant Reader](https://martinfowler.com/bliki/TolerantReader.html).
   Martin Fowler, 2011-05-09.
   Accessed 2026-11-30.
9. [Language Guide (proto 3)](https://protobuf.dev/programming-guides/proto3/), section "Unknown Fields".
   Google, Protocol Buffers documentation.
   Accessed 2026-11-30.
10. [RFC 9413: Maintaining Robust Protocols](https://www.rfc-editor.org/rfc/rfc9413.html).
    Martin Thomson and David Schinazi, Internet Architecture Board, June 2023.
    Accessed 2026-11-30.
