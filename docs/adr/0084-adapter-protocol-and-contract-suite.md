# ADR 0084: The Adapter Protocol's Value Types Live in the Core, Adapters Declare Their Record Sets, Selection Rule, and Ceilings as Data, and a Contract Suite Returns Every Violation

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

An adapter keeps the four methods and the class-level declarations of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md), and the engine milestone, M3a, fills in their details.
Each method takes the context first, a record set's declaration carries each column's role with the members that the lock specification requires, and every value type that the pure core checks is defined in the core.
A source that the lock specification does not name is normalized by a selection rule that its adapter declares as data.
Every requested ID is accounted for, by what `plan` reports missing and by the column that each record set declares as answering a selection.
The adapter contract suite lives in `provsnap.testing` as a plain function that runs an adapter in a fake context and returns every violation, so that a third party can run it with any test framework and without a store.
We chose this because the core must check what an adapter declares without importing the network layer, and because a plugin's author needs the same checks that provsnap's own adapters pass.
The rules that rest on [ADR 0011](0011-public-api-shape.md), [ADR 0031](0031-adapter-protocol-and-plugin-loading.md), the lock specification, and our threat model transcribe decisions we have made.
The signatures, the value types' fields and their module, the selection rule, the accounting, the declared ceilings, the order of the default `fetch`, and the suite's form are proposed and not yet approved.
So are the context's `read_api` and `download`, the adapter base and its exports, and the rule that an adapter opens no file, socket, or process.
So are the engine's checks of each batch, with their exit codes, and `plugin.invalid` for a plugin that breaks a rule.
We approve or change them with the engine milestone's batch of records.

## Context and Problem Statement

[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) fixed the shape of the adapter protocol.
An adapter has four methods, `resolve`, `plan`, `fetch`, and `normalize`, each of which receives an `AdapterContext` that holds a transport bound to the adapter's declared hosts, a blob reader, and the clock.
It declares its `id`, `hosts`, `normalize_version`, and `record_sets` at class level, and `normalize` yields pairs of a record-set name and a record batch.
It does not hash, assign licenses, or write the lock.
That record named the methods and the declarations, but not what each method takes and returns, nor what a declaration holds in detail.
[ADR 0052](0052-milestones-with-local-exit-criteria.md) puts the protocol's first code, its contract suite, and a built-in fixture adapter in the engine milestone.

Five gaps stand between that shape and code.

The first is a declaration's columns.
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) asks for "column roles" and a "date basis" for each record set.
The lock specification, in its section "Field Attributes", gives each role members of its own: a column with the role `date.public` carries `basis`, `bound`, and `accession`, a column with the role `property` carries `unit` and `method`, and a field that lacks them is rejected with `schema.invalid_field`.
Every stored record set has an `_id`, a `_public_on`, and a `_public_precision` in its description (section "Columns and Names").
So a declaration with a role's name and no members, or with one date basis for the whole record set, yields a description that the strict reader refuses.

The second is where the value types live.
[ADR 0008](0008-pure-core-behind-six-ports.md) puts the ports in `src/provsnap/_ports.py`, and that module imports `provsnap._net.policy` and `provsnap._net.urls` at run time.
Our layering guard forbids the pure core to import the network layer, and it follows a core module's imports through provsnap's own modules.
The core is where a declaration, a plan, and a selection are checked, so it cannot take their types from `src/provsnap/_ports.py`.
Two of the types that a planned request and a retrieved artifact need, the enums `ResponseClass` and `ContentEncoding`, are already defined in `src/provsnap/_ports.py`, and the network layer and the store import them from there and compare their members by identity.
The core already defines `MissingReason`, the reasons of the lock specification's section "`select`", in `src/provsnap/_core/selection.py`.

The third is normalization.
The lock specification's section "General Rules", under "Recipe Normalization", writes every default into `content`, fixes the defaults of the three built-in sources, and says that "the specification of any other adapter fixes its own".
A recipe that names a source with no adapter is rejected with `lock.unknown_source`.
Provsnap's recipe normalization, built in the core milestone, knows `rcsb`, `pubchem`, and `chembl` and raises `lock.unknown_source` for every other source, so neither the fixture adapter nor a plugin can be normalized.

The fourth is accounting.
The lock specification's section "`select`" requires that when a source lists IDs, every one of them is "the ID of a selected unit" or a `missing` ID with a reason, such as `removed` or `not_found`.
Our threat model names the failure it guards against: a provider's batch that silently omits an ID, so that a partial selection looks complete.
Its control is that every requested ID that upstream did not return is listed in `select.missing` with a reason.
The protocol does not say who decides which IDs a run selected.

The fifth is the suite.
[ADR 0011](0011-public-api-shape.md) puts "the adapter contract suite and the fakes it runs against" in the public module `provsnap.testing`, while the Confirmation of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) places the suite under `tests/contract/`.
The fakes of the ports that the store milestone built, under `tests/fakes/`, fake the store and the network, which the suite does not run against.
Provsnap's runtime dependencies are `anyio`, `httpx2`, `pydantic`, `pyarrow`, `rfc8785`, `truststore`, and `typer`, so a suite in an installed module cannot rely on `pytest`.

Two more facts bear on the checks.
[ADR 0062](0062-request-and-byte-ceilings.md) sets the defaults of each host's request ceiling and of the byte ceiling "with each adapter's milestone", and a plugin has no milestone.
Our threat model asks that strings be valid Unicode at the adapter boundary, checked with Arrow's full validation, that names and `_id` values be ASCII with stated grammars, and that column names and `_id` values be unique within a record set.
Arrow's `Array.validate` runs "cheap validation checks" by default, and `full=True` runs the thorough ones ([pyarrow `Array.validate`](https://arrow.apache.org/docs/python/generated/pyarrow.Array.html#pyarrow.Array.validate)).
In our probe on Python 3.12.16 with pyarrow 26.0.1, a string array that holds the bytes `FF FE` passed `validate()` and failed `validate(full=True)` with `ArrowInvalid`.

So the question this record answers is what an adapter's methods take and return, what it declares, and where those types live.
It also answers how the core normalizes and accounts for a selection that the lock specification does not describe, and how a third party checks an adapter.

## Decision Drivers

- The core checks every declaration, selection, and plan without importing the network layer, the store, or an adapter's code ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- A declaration yields a schema description that the strict reader accepts, so that a declaration's error shows before any record is hashed.
- Normalization stays pure and writes every default into `content`, for the built-in sources, the fixture, and plugins alike.
- Every requested ID is accounted for, without a second output that every adapter must produce.
- Each body that an adapter reads lands in the store as a blob, so that `verify` and `gc` can find it.
- A third party runs the same contract suite that provsnap's own adapters pass, with any test framework and without a store.
- The protocol stays provisional until 0.1, so that details we get wrong can still change ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).

## Prior Art and Market

Libraries with an interface that third parties implement differ in how they let an implementer check the result.

- **Trio:** its public module `trio.testing` holds `check_one_way_stream` and `check_two_way_stream`, which "Perform a number of generic tests on a custom one-way stream implementation", and raise `AssertionError` "if a test fails" ([Trio testing reference](https://trio.readthedocs.io/en/stable/reference-testing.html)).
  The implementer passes a function that makes the streams.
  The same module holds fakes for tests, `MockClock` and memory streams among them.
  We read Trio 0.35.0 in the installed copy.
- **The pandas library:** its module `pandas.tests.extension.base` is a "Base test suite for extension arrays", and "These tests are intended for third-party libraries to subclass", to check that their extension arrays satisfy the interface ([pandas `tests/extension/base/__init__.py`](https://github.com/pandas-dev/pandas/blob/main/pandas/tests/extension/base/__init__.py)).
  An implementer derives classes from its test classes and supplies `pytest` fixtures, so the suite rests on `pytest`.
  We read pandas 3.1.1 in the installed copy.
- **Python's protocols:** a class derived from `typing.Protocol` is "primarily used with static type checkers", and one marked `runtime_checkable` checks "only the presence of given attributes, ignoring their type signatures" ([`typing.Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)).
  A protocol alone cannot check what a class declares, which is why the suite checks declarations as data.
- **Plugin loaders:** how `pluggy`, `xarray`, Intake, stevedore, and `fsspec` load plugins and resolve name clashes is compared in [ADR 0031](0031-adapter-protocol-and-plugin-loading.md).

| Library | Where the checks live | How an implementer runs them | What a failure gives | Fakes it offers |
| --- | --- | --- | --- | --- |
| Trio | `trio.testing` | Calls a function with a maker of streams | An `AssertionError` | A mock clock and memory streams |
| pandas | `pandas.tests.extension.base` | Derives classes from base classes and supplies `pytest` fixtures | One failed `pytest` test per check | None; the implementer supplies fixtures |
| Provsnap | `provsnap.testing` | Calls `check_adapter` with a scenario | A list of every violation | The fake context the adapter runs in |

Provsnap's suite follows Trio's form, a function in a public module with the fake it needs beside it, and returns every violation rather than stopping at the first.
The people who care are the labs and companies that write a plugin for a private or niche source ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
They need to know that their adapter meets the same rules as provsnap's own before a lock built with it is shared.

## Considered Options

1. The value types in the core, a selection rule declared as data, accounting by `plan` and a declared column, and a suite of plain functions in `provsnap.testing` (chosen).
2. The value types beside the ports, in `src/provsnap/_ports.py`.
3. The fixture named as a fourth source of the lock specification, with plugins refused until a later milestone.
4. Normalization code that each adapter runs.
5. `normalize` also reports the IDs it found.
6. Accounting by record set.
7. A contract suite of `pytest` base classes, or a `pytest` plugin.
8. A default `fetch` that sends a plan's requests at once.

## Decision Outcome

We chose option 1.
Value types defined in the core let the core check a declaration, a selection, and a plan while the layering guard keeps it free of the network layer, and `src/provsnap/_ports.py` exports them again beside the protocols.
A selection rule declared as data keeps normalization pure and covers the fixture and simple plugins with the lock specification's general rules, so that every default is still written out.
Accounting through what `plan` reports and through one declared column meets the lock specification's rule without asking every adapter for a second output.
A suite that returns every violation from a plain function works with any test framework, needs no store, and lets a test assert that the list is empty, as with the store checker of the store milestone.

### Rules

#### Rules We Have Decided

- An adapter has the four methods, the context, the class-level declarations, and the output of `normalize` that [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) states, and it does not hash, assign licenses, or write the lock.
- An adapter's `id` matches `^[a-z][a-z0-9_]{0,31}$`, each record-set name is the adapter's ID, a full stop, and a short name, and `normalize_version` is an integer of at least 1, as the lock specification's sections "Sources and Pins", "Record Sets", and "The Derivation Record" require.
- Each `_id` follows the lock specification's section "The `_id`": its prefix is a Bioregistry prefix where one exists, and otherwise the source's ID, a full stop, and the record set's name in the singular.
- A value that a recipe omits takes a default that is written out in `content`, and an adapter's own specification fixes the defaults of a source that the lock specification does not describe.
- A recipe that names a source with no adapter is rejected with `lock.unknown_source`.
- Every string column of every batch that `normalize` yields passes Arrow's full validation, `validate(full=True)`; column names, role names, and `_id` values are ASCII with stated grammars; and column names and `_id` values are unique within a record set.
- Every requested ID that upstream did not return is listed in `select.missing` with a reason.
- The contract suite fails an adapter that lacks a declaration, or that contacts a host it did not declare through its context ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- `provsnap.testing` holds the adapter contract suite and the fake it runs an adapter in ([ADR 0011](0011-public-api-shape.md)).
- `provsnap.sources` and `provsnap.testing` exist from the engine milestone on, and are provisional until 0.1, like the protocol ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md), [ADR 0090](0090-command-line-interface-and-python-api.md)).
- The documentation states that a plugin is code the user runs, with no sandbox ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **Where the parts live.**
  The engine is `src/provsnap/_engine/`, and the new public packages are `provsnap.sources`, `provsnap.testing`, `provsnap.cli`, and `provsnap.aio`.
  `SourceAdapter`, `AdapterContext`, and `TableStore` are typed protocols in `src/provsnap/_ports.py`, which then holds the six ports of [ADR 0008](0008-pure-core-behind-six-ports.md).
  The protocol's value types, `RecordSetDeclaration`, `SelectionRule`, `Ceilings`, `PlannedRequest`, `Plan`, and `Retrieved`, are defined in `src/provsnap/_core/adapters.py`, which also checks an adapter's declarations, and `src/provsnap/_ports.py` exports them again.
  The enums `ResponseClass` and `ContentEncoding` move from `src/provsnap/_ports.py` into the core, and `src/provsnap/_ports.py` exports them again under the same names, as the same objects, so that every existing import and identity check keeps working.
  The reasons for a missing ID are the core's existing `MissingReason`, reused and not defined a second time.
  No core module imports `src/provsnap/_ports.py` or the network layer.
- **The declarations,** each a class attribute:
    - `id`: the source ID.
    - `hosts`: the origins the adapter may reach, at least one, each `https://<host>` or `https://<host>:<port>`.
      The core checks the form and compares hosts as exact strings, and the engine's discovery checks that each is in the canonical form of provsnap's URL rules.
    - `normalize_version`: the version of the adapter's transform.
    - `record_sets`: a mapping from each full record-set name to its `RecordSetDeclaration`.
    - `selection`: the adapter's `SelectionRule`, absent for the three sources that the lock specification describes.
    - `ceilings`: the request ceiling of each declared host and the byte ceiling of a run of this adapter, whose numbers for the fixture and whose flags [ADR 0089](0089-a-run-of-the-engine.md) sets out.
      The contract suite fails an adapter that lacks one.
- **A record set's declaration** holds the following, and the schema description derived from it must pass the strict schema reader, as [ADR 0086](0086-record-set-tables.md) sets out.
    - Its Arrow schema, with `_id`, `_public_on`, `_public_precision`, and the adapter's own columns, and no other reserved column.
    - Each column's role with the members that the lock specification's section "Field Attributes" requires, such as `basis`, `bound`, and `accession` for `date.public`, or no role.
    - The set of hashed columns, which holds the three reserved columns of the description.
    - The `_id` prefix.
    - The tier ([ADR 0026](0026-as-of-tiers.md)).
    - Whether its inputs are `listed` or `observed`.
    - The column that holds the selection ID that a record answers, `selected_by`, or none.
- **The four methods** are coroutines that take the context first:
    - `resolve(context, source)` returns the releases that upstream lists, or none for a rolling source, and the upstream state marker that the lock's `context` records, or none.
    - `plan(context, source, pin)` returns a `Plan`: its planned requests, and the requested IDs that it already knows to be missing, each with its reason from the lock specification.
    - `fetch(context, plan)` returns one `Retrieved` for each planned request, in the plan's order, and has a default.
    - `normalize(context, source, retrieved)` is an asynchronous iterator of pairs of a declared record-set name and an Arrow record batch, called once for each retrieved artifact whose request is marked for normalizing.
- **A planned request** holds its URL, its response class, `api` or `file`, its declared size in bytes or none, and the unpacked size that the store's preflight counts ([ADR 0076](0076-disk-space-before-and-during-a-run.md)).
  It also holds the artifact's name when the response is a pinned artifact, or none when it is observed, and whether it is normalized.
  The engine computes each request's origin with provsnap's URL rules and hands it to the core beside the request, so that the core counts requests by a string it is given.
- **A retrieved artifact** holds its request, its redacted URL, the blob's `raw_sha256` and `content_sha256`, its size, its content encoding, and the decoded body of an API response, or none for a file.
- **The context** also offers `read_api(url)` and `download(request)`, which go through the bound transport and store each body as a blob, so that the default `fetch`, and any adapter that uses them, stores each body it reads.
  Its blob reader reads by `raw_sha256` and hashes every read ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
- **The default `fetch`** sends the plan's requests one at a time, in the plan's order, and stops at the first failure: an `api` request through `read_api`, and a `file` request through `download`.
- **The adapter base.**
  `provsnap.sources` exports the adapter base class, which implements the default `fetch` and leaves the other three methods and the declarations to its subclass, together with the protocols, the value types, and the reasons of `MissingReason`.
  Its docstring states that a plugin is code the user runs, with no sandbox.
  An adapter never opens a file, a socket, or a process, and the layering guard checks that it makes none of the imports that [ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md) forbids an adapter.
- **The selection rule** is data: the recipe's parts that the adapter takes, among `ids`, `ids_file`, and `record_sets`; one anchored ASCII pattern that an ID matches exactly, with no case folding; and the adapter's default record sets.
  The core then applies the lock specification's general rules: IDs are checked against the pattern, deduplicated, and sorted in byte order, and record sets are checked against the declared names, deduplicated, sorted, and defaulted.
  The `window` is null, the `options` are `{}`, and the pin follows the section "The Pin".
  A part that the rule does not take is rejected with `recipe.invalid_selection`.
  The three sources that the lock specification describes keep the core milestone's normalization unchanged.
- **The accounting.**
  An ID that a record of a selected record set answers, through the column that the record set declares as `selected_by`, is in `select.ids`.
  An ID that `plan` reported is in `select.missing` with the reason that `plan` gave.
  Every other requested ID is in `select.missing` with the reason `not_found`.
  The engine fills each record's `_artifact` from the artifact that `normalize` was called with.
- **The engine's checks of each batch.**
  The engine checks each batch that `normalize` yields: a declared name, exactly the declared schema, every string column through `validate(full=True)`, each `_id` against the lock specification's grammar and the declared prefix, and no reserved column but the three that the description holds.
  A failure in a value from a response is a data error whose origin is upstream, exit 6.
  A failure in a built-in adapter's schema or prefix is a defect in what provsnap ships, exit 1 ([ADR 0070](0070-one-order-for-every-error-family.md)), and one in a plugin's is `plugin.invalid`, exit 2, as below.
- **A plugin that breaks a rule.**
  A loaded plugin whose class breaks a rule of this record, declares a host that is not in the canonical form, or plans against the planner's rules of [ADR 0089](0089-a-run-of-the-engine.md) fails with `plugin.invalid`, a usage error, exit 2, a code that [ADR 0090](0090-command-line-interface-and-python-api.md) lists.
  The same in a built-in adapter is a defect, exit 1, and an exception raised by a plugin's own code is not provsnap's, so it ranks at the internal place, exit 1 ([ADR 0070](0070-one-order-for-every-error-family.md)).
- **The contract suite.**
  `provsnap.testing.check_adapter(adapter_class, scenario)` runs an adapter through its four methods in the fake context of `provsnap.testing` and returns every violation as a list, which a test asserts is empty.
  A scenario gives the normalized source, the release listing, and the bytes that the fake context answers for each URL.
  The suite fails an adapter in each of these cases.
    - It lacks a declaration, or its declaration breaks a rule of this record.
    - It reaches a host it did not declare, since the fake context refuses every URL that does not start with a declared host followed by `/`.
    - Its plan requests one URL twice.
    - Its `normalize` yields a name it did not declare, a batch whose schema is not the declared one, or a string column that fails `validate(full=True)`.
    - Its `normalize` yields an `_id` that breaks the grammar or the declared prefix, a duplicate `_id` within a record set, or a reserved column other than the three it supplies.
    - It leaves out a requested ID without listing it, when the scenario's answer omits one record, which the suite's accounting through the core must list in `select.missing` with a reason.
    - Its `fetch` returns a `Retrieved` that its context did not produce, so that no body escapes the store.
- **The suite's reach.**
  `provsnap.testing` imports the core and `src/provsnap/_ports.py`, and nothing of the network layer, the store, the engine, or the command-line interface, so that a third party can run the suite without a store.
  Its fake context is held in memory and opens no file.
  The module's docstring documents the suite for adapter authors and says that it is provisional until 0.1.
  Its public names are `check_adapter`, the scenario's type, and the fake context.
  The fakes of the ports, under `tests/fakes/`, stay there, since the suite does not run against them.

### Consequences

- Good: the core checks a declaration, a selection, and a plan with no import of the network layer, and the same checks run in the engine and in the suite.
- Good: a declaration that yields a description the strict reader would refuse fails in the suite and before a run hashes any record.
- Good: the fixture adapter and simple plugins are normalized purely, with every default written out, so one recipe gives one `content` whoever wrote the adapter.
- Good: every requested ID is accounted for without a second output from `normalize`, and the suite checks it with an answer that omits a record.
- Good: a plugin's author runs the suite with `pytest`, `unittest`, or a script, and needs no store.
- Bad: a selection rule takes only `ids`, `ids_file`, and `record_sets`, so a plugin that needs a date window or options of its own must wait for a later record that adds parts.
- Bad: `normalize` is called once for each artifact, so an adapter whose records each need several artifacts needs a revision of the protocol before 0.1.
- Bad: a default `fetch` that sends one request at a time is slower than one that overlaps requests, on hosts that allow it.
- Neutral: `src/provsnap/_ports.py` exports again types that the core defines, so a reader of the ports finds them there.
- Risk: the suite checks an adapter only through its context, so an adapter that opens its own socket passes it ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)); our threat model records that a plugin runs with no sandbox.

### Confirmation

The engine milestone's tests check these rules, those proposed for approval among them; none of them exists yet on `dev`, and each arrives with the code it tests.

- `tests/unit/core/test_adapters.py` checks each value type's validation and each rule of a declaration, among them a declaration whose description the strict schema reader refuses.
  `tests/unit/net/test_ports.py` checks the protocols, and that each name that the module exports again, the two moved enums among them, is the core's own object.
  `ty` checks that the fixture adapter and the engine's context satisfy their protocols.
- The tests of `provsnap.sources` check the default `fetch` against a fake context: one test for each response class, one that the requests go in the plan's order, and one that a failed request ends it.
- The core's tests of declared normalization and of planning check the selection rule and the accounting, `not_found` included.
- `tests/contract/test_adapter_suite.py` runs the suite on toy adapters: one that passes, and one for each rule of the suite, each failing with that rule's violation and no other.
  It compares the public names of `provsnap.testing` with a committed list.
  `tests/contract/test_fixture_adapter.py` runs the suite on the fixture adapter ([ADR 0085](0085-fixture-adapter.md)).
- The tests of the engine's discovery check the plugin rules of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) with a test-only distribution, `plugin.invalid` for a host that is not in the canonical form among them.
- The engine milestone's review shows the suite's undeclared-host case failing when the context hands an adapter the run's client unbound, and the missing-ID case failing when the accounting drops `not_found`.
  It shows the batch cases failing when full validation, the prefix check, or the duplicate check is skipped.

## Pros and Cons of the Options

### Value Types in the Core, a Declared Selection Rule, Declared Accounting, and a Plain Suite

The rules above.

- Good, because the core checks what an adapter declares without depending on an input or output layer.
- Good, because normalization stays pure and declarative, and windows and options can come later in a record that adds parts without breaking an adapter.
- Good, because the suite needs neither a store nor a test framework.
- Bad, because the value types and the protocols live in two modules, joined by an import.

### Value Types Beside the Ports

Define every type of the protocol beside the protocols, as the existing ports do.

- Good, because one module would hold the whole protocol.
- Bad, because `src/provsnap/_ports.py` imports the network layer, so a core module that imported a type from it would break the layering guard, even under `TYPE_CHECKING`, since the guard follows the imports of the core.

### The Fixture as a Fourth Source of the Lock Specification

Name `fixture` in the lock specification beside `rcsb`, `pubchem`, and `chembl`, and refuse plugins with `lock.unknown_source` until a later milestone.

- Good, because the core's normalization would stay closed over sources it knows by name.
- Bad, because it needs an amendment of the lock specification for a source that exists only for tests.
- Bad, because the tests of plugin loading would have no plugin that runs.

### Normalization Code That Each Adapter Runs

Let each adapter normalize its own selection and return the normalized source.

- Good, because an adapter could also normalize the window and the options.
- Bad, because it puts plugin code inside the pure step, and nothing would check that the defaults are written out.

### `normalize` Also Reports the IDs It Found

Have `normalize` return, beside its batches, the selection IDs that its records answer.

- Good, because it would cover records keyed apart from the selection.
- Bad, because every adapter would produce a second output, which the engine must reconcile with the records.

### Accounting by Record Set

Account for requested IDs in each record set rather than for each source.

- Good, because a record set that answers fewer IDs than another would say so.
- Bad, because the lock has one `select.missing` for each source, so the counts would have no place in the lock.

### A Suite of `pytest` Base Classes, or a `pytest` Plugin

Ship base test classes that an author derives classes from, as pandas does, or a plugin that registers fixtures.

- Good, because failures would show as ordinary failed tests in the reports of `pytest`.
- Bad, because `pytest` is not a runtime dependency of provsnap, and we add no dependency for the suite.
- Bad, because it would tie a plugin author's tests to one framework.

### A Default `fetch` That Sends Requests at Once

Overlap the plan's requests in the default `fetch`, within the client's limits.

- Good, because a plan of many requests to a host that allows parallel requests would finish sooner.
- Bad, because the journal's order would differ between runs, and several failures could each hold a download open at once, which the store's limits on open files must then bound.
- Neutral, because the client's rate limits and caps hold either way ([ADR 0033](0033-network-politeness.md)).

## Open Questions and Further Research

- How should the protocol serve records that each need several artifacts, or that are keyed apart from the selection?
  `normalize` is called once for each artifact, and accounting rests on one declared column.
  The first adapter that needs more, likely PubChem's annotations, would show which revision before 0.1 fits (research priority: medium).
- Should a declared selection rule take a date window and options?
  The general rules of the lock specification already cover both for the built-in sources, and a plugin that needs either would show the parts to add (research priority: medium).
- Does a default `fetch` that sends one request at a time cost a real adapter much time?
  A timing of the RCSB adapter's plans with requests in order and overlapped, under the same politeness limits, would tell us whether the default should change (research priority: low).
- Can the suite detect an adapter that bypasses its context, for example by running the adapter under our tests' network guard and failing on any socket that is not loopback?
  It would catch an accidental bypass and not a deliberate one, as [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) notes (research priority: medium).
- Do plugin authors find a list of violations as easy to act on as a failed test?
  A short survey of the first plugin authors would tell us whether to add a helper that turns the list into test failures (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the six ports, which `src/provsnap/_ports.py` holds once `SourceAdapter` and `TableStore` arrive.
- [ADR 0011](0011-public-api-shape.md): `provsnap.testing` and the adapter base in `provsnap.sources` as public surface.
- [ADR 0026](0026-as-of-tiers.md): the tier that each record set declares.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the protocol and the plugin rules whose details this record fills in.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the engine milestone, which brings the protocol, its suite, and the fixture adapter.
- [ADR 0062](0062-request-and-byte-ceilings.md): the ceilings that each adapter declares.
- [ADR 0070](0070-one-order-for-every-error-family.md): the places at which a batch's failure and a plugin's own exception rank.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the hashing blob reader that the context holds.
- [ADR 0076](0076-disk-space-before-and-during-a-run.md): the preflight that counts each planned request's sizes.
- [ADR 0085](0085-fixture-adapter.md): the fixture adapter, the first adapter built to this protocol.
- [ADR 0086](0086-record-set-tables.md): the schema description derived from a declaration, and the tables the engine writes.
- [ADR 0089](0089-a-run-of-the-engine.md): the run that composes the adapters, the planner's checks, and the ceilings' numbers and flags.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the public modules and the error codes that this record uses.
- [ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md): the layering rules for `provsnap.sources` and `provsnap.testing`.

## References

1. [pyarrow.Array](https://arrow.apache.org/docs/python/generated/pyarrow.Array.html#pyarrow.Array.validate), method `validate`.
   Apache Arrow, pyarrow 26.0.1, read in the installed copy.
   Accessed 2026-12-07.
2. [trio.testing](https://trio.readthedocs.io/en/stable/reference-testing.html), functions `check_one_way_stream` and `check_two_way_stream`.
   The Trio project, Trio 0.35.0, read in the installed copy.
   Accessed 2026-12-07.
3. [pandas/tests/extension/base/__init__.py](https://github.com/pandas-dev/pandas/blob/main/pandas/tests/extension/base/__init__.py).
   The pandas development team, pandas 3.1.1, read in the installed copy.
   Accessed 2026-12-07.
4. [typing: Support for type hints](https://docs.python.org/3/library/typing.html#typing.Protocol), class `Protocol`.
   Python Software Foundation, Python 3.12.16, read in the installed copy.
   Accessed 2026-12-07.
