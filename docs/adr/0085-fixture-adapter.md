# ADR 0085: A Built-in Fixture Adapter Serves Data Shipped with Provsnap Through a Transport Inside the Process, with an Exact and a Forward Record Set

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

Provsnap ships a built-in adapter, `fixture`, whose data are files written for provsnap and dedicated `CC0-1.0`, served at the origin `https://fixtures.provsnap.invalid` by a transport of the engine's that answers from those files inside the process.
A run of the fixture goes through the same client, journal, ceilings, preflight, revalidation, and store as a run of any provider, so the whole engine can be built, reviewed, and tested before any provider's adapter exists, with no network.
It offers two record sets: `fixture.items`, of tier `exact`, from a pinned file, and `fixture.notes`, of tier `forward`, from an observed response, so that each side of the outcome table of [ADR 0026](0026-as-of-tiers.md) has a record set to test.
We chose this because [ADR 0052](0052-milestones-with-local-exit-criteria.md) gives the fixture adapter two tasks: to let the engine be reviewed before any provider code exists, and to give adapter authors a worked example.
That the engine milestone ships the adapter, that its data are never licensed Apache-2.0, and that it checks each response against a strict schema transcribe decisions we have made.
Its reserved ID, its server and the ETags it sends, and its data and their `README.md` are proposed and not yet approved.
So are its record sets with their `_id` templates, roles, and tiers, its selection rule, its transform, and its ceilings.
So is the code with which a response that breaks the strict schema of any built-in adapter fails, the fixture's among them: `record.column_mismatch`, exit 6.
We approve or change them with the engine milestone's batch of records.

## Context and Problem Statement

[ADR 0052](0052-milestones-with-local-exit-criteria.md) puts in the engine milestone, M3a, "a built-in fixture adapter for local files", beside the engine, `lock`, `verify`, tables, the command-line skeleton, and the adapter contract suite.
It gives the reason: the fixture adapter "lets the engine be reviewed before any provider code exists, and it gives third-party adapter authors a worked example".
The milestone's exit criterion is `lock` and `verify` working end to end on that adapter, on a fresh store, with no network.
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) makes the protocol public only after the three built-in adapters and the fixture adapter have used it.

Two rules pull against "local files".
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) has an adapter reach the network only through the transport in its context.
The protocol of [ADR 0084](0084-adapter-protocol-and-contract-suite.md) has it open no file, socket, or process, so that each body it reads passes through the client and lands in the store.
An adapter that read its files itself would skip the client, the journal, the ceilings, the store's preflight, and revalidation, which are most of what the engine milestone builds.
And a network server, even on loopback, needs a socket and a process that someone starts before each run.

The lock specification asks two things of an adapter's decision record.
Its section "The `_id`" says that "The template of each record set's `_id` is fixed by its adapter's decision record".
Where no Bioregistry prefix exists, the prefix is the source's ID, a full stop, and the record set's name in the singular.
Its section "Record Sets" says that "A writer does not choose a tier".
For a record set made from a recipe, "the adapter's decision record fixes how the tier follows from the normalized selection and from the ID and the version of the transform".
Its section "General Rules", under "Recipe Normalization", leaves the defaults of a source that it does not describe to that source's own specification.
This record is that decision record for `fixture`.

Three decisions bound the data and what the adapter does with a response.
[ADR 0006](0006-data-is-never-apache-licensed.md) licenses no data file Apache-2.0: a fixture is `CC0-1.0` or public domain, while code and documentation are Apache-2.0.
[ADR 0047](0047-reuse-and-spdx-headers.md) has `REUSE.toml` give the license of each file that carries no header.
[ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md) has every built-in adapter check each response against a strict schema, under which a key that the schema does not name, or a required key that is missing, is a typed error and never a null.

The outcome table of [ADR 0026](0026-as-of-tiers.md) gives a difference from upstream on an `exact` record set an integrity failure, and on the other three tiers drift.
Its Confirmation plans a scenario test for each cell of that table, "through a fixture adapter whose tier can be switched".
`verify` arrives in the engine milestone and `sync` in a later one, so the engine milestone tests the row of the local store, and the later milestones the rows of upstream.

So the question this record answers is what the fixture adapter is, how it reads the files it ships with, what its data and record sets are, and how its tiers, `_id` values, and defaults follow from a recipe.

## Decision Drivers

- The fixture exercises the whole engine, the client, the journal, the ceilings, the preflight, revalidation, and the store, with no network and no server started by hand.
- The adapter itself opens no file, as every adapter does not, so it is a worked example that a plugin author can copy.
- The data can be shared and reused without conditions, and their license is machine-checked.
- One recipe gives one snapshot ID on every supported Python and on every machine, so the fixture's data are fixed bytes.
- The data reach the cases that the engine's tests need: a removed ID, an absent ID, two releases, and strings that hold control and bidirectional characters.
- The fixture serves the tests of both sides of the outcome table, `exact` and the other tiers.
- Tests can make failures and changed upstream data without editing what provsnap ships.

## Prior Art and Market

Libraries ship example data, and HTTP libraries answer requests inside the process, in several ways.

- **SciPy:** `scipy.datasets` keeps its dataset files in separate repositories, and calling a dataset function "downloads the dataset files over the network once, and saves the cache" ([SciPy datasets](https://docs.scipy.org/doc/scipy/reference/datasets.html)).
  A registry maps each file's name to its SHA-256 hash, which Pooch uses "to handle and verify the downloads".
  We read SciPy 1.18.1 in the installed copy.
- **`httpx2`:** the HTTP library behind provsnap's transport ([ADR 0032](0032-httpx2-behind-one-transport-module.md)) has a `MockTransport` that calls a handler with each request and returns the handler's response.
  Its `WSGITransport` sends each request directly to a web application in the same process, so a client can be answered with no socket ([`httpx2`](https://github.com/pydantic/httpx2)).
  We read `httpx2` 2.17.0 in the installed copy.
- **Trio:** `trio.testing.memory_stream_pair` creates "a connected, pure-Python, bidirectional stream", which its documentation likens to a version of `socket.socketpair` with no operating system involved ([`trio.testing`](https://trio.readthedocs.io/en/stable/reference-testing.html)).
  We read Trio 0.35.0 in the installed copy.

| Approach | Where the data live | Needs the network | What answers a request |
| --- | --- | --- | --- |
| SciPy datasets | Separate repositories, cached after the first download | Once, then the cache | The upstream host |
| `httpx2` `MockTransport` | Wherever the test's handler finds them | No | A function in the process |
| Provsnap's fixture | The installed package | No | A transport of the engine that reads the package's files |

Provsnap's fixture sits between the two: like the datasets of SciPy, its files are named and hashed, and like the mock transport of `httpx2`, they are served inside the process.
They sit behind the same client that a provider's requests use.
The people who care are the reviewers of each milestone, who can run `lock` and `verify` with no network, and the authors of plugins, who get an adapter to read and copy that passes the contract suite.

## Considered Options

1. A built-in adapter whose data ship with provsnap and are served by an in-process transport of the engine's, with an `exact` and a `forward` record set (chosen).
2. The adapter reads its files itself in `fetch`, with no client.
3. A loopback HTTP server serves the files.
4. As option 1, with four record sets, one for each tier.
5. The fixture as a plugin outside provsnap's built-in adapters.

## Decision Outcome

We chose option 1.
Serving the files through a transport that the run's one client reaches means that a fixture run sends its requests through the same journal, ceilings, preflight, revalidation, and store as a provider's.
So the engine is reviewed whole before any provider code exists.
The adapter itself opens no file, so it is an honest example for plugin authors, and the server, which is the engine's, opens the files through the walk that the engine reads a recipe's files with, which follows no link.
Two record sets cover both sides of the outcome table, since it separates only `exact` from the three other tiers.
A built-in adapter's records are licensed by the shipped registry, so the exit criterion's lock can show the whole licensing path.

### Rules

#### Rules We Have Decided

- The engine milestone ships a built-in fixture adapter that reads local files, so that the engine can be reviewed before any provider code exists and adapter authors have a worked example ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- The adapter protocol becomes public only after the fixture adapter and the three built-in adapters have used it ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- The fixture's data files are never licensed Apache-2.0: they are `CC0-1.0` or public domain ([ADR 0006](0006-data-is-never-apache-licensed.md)), and `REUSE.toml` names their license ([ADR 0047](0047-reuse-and-spdx-headers.md)).
- The fixture adapter, a built-in adapter, checks each response it reads against a strict schema ([ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md)).
  A key that the schema does not name, or a required key that is missing, is a typed error and never a null.
- File hosts are revalidated with ETags where they send them, and API responses are fetched again, never revalidated ([ADR 0077](0077-revalidating-stored-files.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **A built-in adapter.**
  The fixture adapter ships with provsnap, so its ID, `fixture`, is reserved as the IDs of the three providers' adapters are ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)), and its records are licensed by the rules of the shipped registry ([ADR 0091](0091-shipped-license-registry.md)), not by the rule for plugins.
- **Its origin and its server.**
  Its one host is `https://fixtures.provsnap.invalid`.
  The engine's routing transport sends that origin to the fixture's server, `src/provsnap/_engine/fixture_server.py`, a `Transport` that answers from the files under a data root, and sends every other origin to provsnap's HTTP transport ([ADR 0089](0089-a-run-of-the-engine.md)).
  The engine gives the server the package's directory `src/provsnap/sources/fixture/data/`, and a test may give it another data root, to make failures and changed upstream data.
- **What the server answers.**
  It answers `GET` only: 200 with the file's bytes, its `Content-Length`, and a strong `ETag` made from its SHA-256; 304 when `If-None-Match` names that ETag; and 404 for a path with no file.
  So, under [ADR 0077](0077-revalidating-stored-files.md), a repeated `lock` downloads none of the fixture's promoted files.
  It opens each file by walking from the data root's descriptor without following a link, as the engine reads a recipe's files, so it refuses a link and a path that leaves the data root.
- **The data.**
  The data are written for provsnap and dedicated `CC0-1.0`: a release listing, an index of each release's IDs with any that were removed, a pinned gzip file of items, and an observed JSON file of notes.
  They hold at least two releases, so that an `as_of` date resolves between them, and each release's index declares the sizes of that release's files.
  Some notes hold the characters U+001B (escape), U+000D (carriage return), U+0007 (bell), U+202E, and U+2066, and the tables keep them unchanged, since provsnap escapes such characters when it prints them and never in its data ([ADR 0090](0090-command-line-interface-and-python-api.md)).
  One ID of a release is listed as removed, which `plan` reports with the reason `removed`.
- **The record sets.**
  `fixture.items` is of tier `exact`, its inputs are `listed`, and it is read from the pinned gzip file.
  `fixture.notes` is of tier `forward`, its inputs are `observed`, and it is read from the notes response.
  The tier of each follows from its name alone: it is the same for every selection and pin, under version 1 of the transform `fixture.normalize`.
  Each declares as `selected_by` the column that holds the fixture's ID.
- **The `_id` templates.**
  A record of `fixture.items` has the `_id` `fixture.item:` followed by its fixture ID, and a record of `fixture.notes` has `fixture.note:` followed by its fixture ID.
  A fixture ID matches `^[a-z0-9]{4}$`, so no component of the template needs percent-encoding.
- **The roles.**
  `_public_on` has the role `date.public` with `basis` `first_public`, the data's field that the date comes from, `bound` `exact`, and `accession` true, and at least one column has the role `property` with its `unit` and `method`.
- **The selection rule.**
  The adapter takes the recipe's `ids`, `ids_file`, and `record_sets`; an ID matches `^[a-z0-9]{4}$`; and both record sets are the default ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)).
- **A response that breaks the schema.**
  A response that breaks the strict schema of a built-in adapter, the fixture's among them, fails with the lock specification's `record.column_mismatch`, whose origin is upstream, exit 6.
  [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md) asks for a typed error and names no code, and `record.column_mismatch` is the lock specification's condition for a member that is missing or not described.
- **The transform** is `fixture.normalize`, version 1, with empty `params`, a null `seed`, no `tools`, and `recompute` `exact`.
- **Its ceilings** are the numbers that [ADR 0089](0089-a-run-of-the-engine.md) proposes for the fixture's host and for a run of the fixture.
- **The data's README.**
  A `README.md` beside the data, licensed Apache-2.0 as the README files under `tests/` are, says what each file is and that the data are dedicated `CC0-1.0`.
  It also says how the tier of each record set follows from the selection, and how to write a recipe for the fixture.

### Consequences

- Good: `lock` and `verify` run end to end with no network and no server started by hand, through every part of the engine that a provider's run uses.
- Good: a plugin author can read an adapter that passes the contract suite and opens no file.
- Good: the data are committed bytes in the package, so one recipe gives one snapshot ID on every supported Python and machine.
- Good: the later milestones can test the upstream rows of the outcome table with the two record sets, by giving the server a data root whose files have changed.
- Bad: the fixture's data and its README are files that the installed package must carry, and a wheel that left them out would leave the fixture without data; the gate that installs the built package would show it.
- Bad: the fixture's tiers are fixed by name, so a test of the `membership` or `dated` rows uses the `forward` record set, which the outcome table treats alike.
- Neutral: the fixture's hostname is never looked up, because its origin never reaches the HTTP transport.
- Risk: a fixture that drifts from what real providers send could let the engine pass with a gap that the first provider's adapter finds; the RCSB adapter's recorded fixtures in the next milestone are where we would notice.

### Confirmation

The engine milestone's tests check these rules, those proposed for approval among them; none of them exists yet on `dev`, and each arrives with the code it tests.

- The server's tests answer each status and refuse a link and a path that leaves the root, on data trees of their own.
- The fixture adapter's tests run `resolve`, `plan`, and `normalize` on the shipped data: `plan` reports the removed ID with `removed`, and `normalize` yields no record for an absent ID.
  A response with a renamed key and one with a missing key each fail with `record.column_mismatch`, exit 6 ([ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md)).
- `tests/contract/test_fixture_adapter.py` runs the contract suite of [ADR 0084](0084-adapter-protocol-and-contract-suite.md) on the fixture adapter.
- `reuse lint` and the fixture-license guard check that the shipped data are `CC0-1.0`, never Apache-2.0 ([ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md)).
- The exit criterion's test locks a recipe of both record sets, with an ID file that holds a removed and an absent ID and a past `as_of`.
  It runs in two fresh stores on every supported Python, and expects one snapshot ID, the one committed in the test.

## Pros and Cons of the Options

### A Built-in Adapter Served by a Transport Inside the Process

The rules above.

- Good, because the whole engine runs, from the client to the store, with no network.
- Good, because the adapter opens no file, as the protocol asks of every adapter.
- Bad, because the engine holds a server and a routing transport that only the fixture uses.

### The Adapter Reads Its Files Itself

The fixture's `fetch` opens its files with no client.

- Good, because it is the simplest adapter to write.
- Bad, because the adapter would touch the disk, against the protocol, and would be a poor example for plugin authors.
- Bad, because the client, the journal, the ceilings, the preflight, and revalidation would go untested until the first provider's adapter.

### A Loopback HTTP Server

A server on the loopback interface, like the fault server of the network milestone's tests, serves the files.

- Good, because the HTTP transport itself would run too.
- Bad, because every run would need a socket and a server, and a user running the command-line tool on the fixture would have to start one first.

### Four Record Sets, One for Each Tier

As the chosen option, with a record set of each tier.

- Good, because a test could name a record set of any tier.
- Bad, because the outcome table separates only `exact` from the other three tiers, so two record sets test every row, and two more add data and code for no new case.

### The Fixture as a Plugin

Ship the fixture as a separate distribution that registers an entry point.

- Good, because it would exercise plugin loading in every run.
- Bad, because a plugin's records are unverified under [ADR 0031](0031-adapter-protocol-and-plugin-loading.md), so the exit criterion's lock could never show a verdict of `ok`.
- Bad, because it would check nothing that the tests of plugin loading, which use distributions of their own, do not already check.

## Open Questions and Further Research

- Should the fixture offer a record set whose tier the recipe can switch, as the Confirmation of [ADR 0026](0026-as-of-tiers.md) first planned?
  The lock specification lets the adapter's record fix how the tier follows from the selection, so a switch is possible; whether the later milestones' scenario tests need more than the two record sets would tell us (research priority: low).
- Does the fixture's data reach every case that the provider adapters will meet, such as a release that spans a weekly update, or a record that needs several artifacts?
  A review of the first two provider adapters' recorded responses against the fixture would tell us what to add (research priority: medium).
- Do plugin authors find the fixture a useful example?
  A short survey of the first plugin authors would tell us whether a smaller example, with no server, would serve them better (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0006](0006-data-is-never-apache-licensed.md): the fixture's data are `CC0-1.0`, never Apache-2.0.
- [ADR 0026](0026-as-of-tiers.md): the tiers and the outcome table that the two record sets serve.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the protocol, reserved IDs, and the rule for plugins' licenses.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the HTTP transport, which the fixture's origin never reaches.
- [ADR 0047](0047-reuse-and-spdx-headers.md): the license annotations in `REUSE.toml`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the fixture adapter's place and purpose in the engine milestone.
- [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md): the strict schema that every built-in adapter checks responses against.
- [ADR 0077](0077-revalidating-stored-files.md): the revalidation that the fixture's ETags exercise.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): the protocol details and the contract suite that the fixture adapter follows.
- [ADR 0089](0089-a-run-of-the-engine.md): the routing transport and the fixture's ceilings.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the printer that escapes the control characters in the fixture's notes.
- [ADR 0091](0091-shipped-license-registry.md): the shipped registry's rules for the fixture's record sets.
- [ADR 0092](0092-mutation-testing-and-guards-of-the-engine.md): the fixture-license guard over the shipped data.

## References

1. [Datasets (scipy.datasets)](https://docs.scipy.org/doc/scipy/reference/datasets.html).
   The SciPy community, SciPy 1.18.1, read in the installed copy.
   Accessed 2026-12-07.
2. [httpx2](https://github.com/pydantic/httpx2), classes `MockTransport` and `WSGITransport`.
   Pydantic, `httpx2` 2.17.0, read in the installed copy.
   Accessed 2026-12-07.
3. [trio.testing](https://trio.readthedocs.io/en/stable/reference-testing.html), function `memory_stream_pair`.
   The Trio project, Trio 0.35.0, read in the installed copy.
   Accessed 2026-12-07.
