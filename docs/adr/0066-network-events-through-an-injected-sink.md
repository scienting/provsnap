# ADR 0066: Network Events Reach the Run Journal Through an Injected Sink, Not a New Port

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

The network edge hands each event that it records, such as an attempt, a redirect hop, or a wait, to a sink: a plain callable that takes one event, passed in by the code that builds the network client.
The sink is an argument, not a port, so `src/provsnap/_ports.py` keeps the six ports of [ADR 0008](0008-pure-core-behind-six-ports.md), and the network code never learns where its events go.
The network milestone's tests pass a sink that appends to a list, and the store milestone passes one that writes the run journal file of [ADR 0037](0037-store-and-catalog-consistency.md).
We chose the narrowest seam that lets the network be built and tested before the journal file exists, and that adds no port that a fake and a contract suite would then have to follow.

## Context and Problem Statement

Four earlier records describe the run journal, and none says how an event gets into it.
[ADR 0033](0033-network-politeness.md) gives the journal one line for each attempt, redirect hop, and wait, holding monotonic and wall-clock times, the host, the method, the path with secrets redacted, the status, the byte count, and the attempt number.
It makes the journal evidence of politeness, checked against the fault-injection server's own arrival log, the independent witness.
[ADR 0032](0032-httpx2-behind-one-transport-module.md) adds that the journal records the trust source of each run and, by host only, any proxy used.
[ADR 0037](0037-store-and-catalog-consistency.md) puts the file at `runs/<run_id>/run.jsonl`, one per run, linked from the snapshot directory when a run succeeds, so that a failed run keeps a journal that explains it.
[ADR 0009](0009-anyio-for-concurrency.md) expects a closing journal event when a run is interrupted.

The six ports of [ADR 0008](0008-pure-core-behind-six-ports.md), `Transport`, `BlobStore`, `TableStore`, `Catalog`, `Clock`, and `SourceAdapter`, include none for the journal.
That record says that every effect sits behind one of the six ports, and that the engine is tested against in-memory fakes of the ports.
Shared contract suites hold the fakes and the real implementations of `Transport`, `BlobStore`, and `SourceAdapter` to the same behavior.

The order of the milestones adds a constraint.
[ADR 0052](0052-milestones-with-local-exit-criteria.md) builds the network first, in M2a, and the store, the catalog, and the run journal after it, in M2b.
The network milestone produces the events, and its tests check them against the fault server's arrival log ([ADR 0033](0033-network-politeness.md)), but the file that will hold them does not exist until the next milestone.
So the network code needs somewhere to put its events that works without the store, and the store needs a way to receive them that does not make the network code depend on it.

So the question this record answers is how the events of the network edge reach the run journal.

## Decision Drivers

- The network milestone can be built and tested completely before the journal file exists.
- The network code does not depend on the store.
- A test can read every event that a run produced, in order, without a file.
- A new port, with its own fake and contract suite, is added only where it earns that cost.
- The journal stays separate from the user's logging configuration.
- Events reach the journal as typed values, not as formatted text.

## Prior Art and Market

HTTP clients and logging libraries that let a caller observe what they do mostly take a callable.

- **`httpx2`, as `httpx`:** event hooks are lists of callables, one list for requests and one for responses, and a `request` hook runs "after a request is fully prepared, but before it is sent to the network" ([HTTPX event hooks](https://www.python-httpx.org/advanced/event-hooks/)).
- **Requests:** a hook is passed as `hooks={'response': print_url}`, and the documentation says "Your callback function must handle its own exceptions" ([Requests advanced usage](https://requests.readthedocs.io/en/latest/user/advanced/)).
- **`aiohttp`:** client tracing is a `TraceConfig`, "the configuration object used to trace requests launched by a `ClientSession` object", whose signals take handlers with the signature `async def on_signal(session, context, params)` ([aiohttp tracing reference](https://docs.aiohttp.org/en/stable/tracing_reference.html)).
- **Loguru:** a sink is "An object in charge of receiving formatted logging messages and propagating them to an appropriate endpoint", and may be "A callable (such as a simple function) like `lambda msg: print(msg)`" ([Loguru `logger.add`](https://loguru.readthedocs.io/en/stable/api/logger.html)).
- **The OpenTelemetry SDK** takes the other route: a span processor "is an interface which allows hooks for span start and end method invocations" ([OpenTelemetry tracing SDK](https://opentelemetry.io/docs/specs/otel/trace/sdk/)).
  An exporter "defines the interface that protocol-specific exporters must implement", and each of the two has methods to shut down and to flush.
- **Python's standard logging** routes records through loggers to handler objects, and asks libraries to leave handlers to "the application developer who uses your library" ([Python Logging HOWTO](https://docs.python.org/3/howto/logging.html)).

Python's typing rules support both shapes: a plain `Callable` type, or, where a callable needs keyword parameters, defaults, or overloads, a protocol "with a `__call__` member" ([Python typing specification, callables](https://typing.python.org/en/latest/spec/callables.html)).
In the terms of [ADR 0008](0008-pure-core-behind-six-ports.md), which follows Cockburn's hexagonal architecture, a port is a purposeful conversation with the outside, backed by adapters, a fake, and a contract suite.

| Tool | Seam | Shape | Lifecycle methods |
| --- | --- | --- | --- |
| `httpx2` event hooks | Lists of callables on the client | Callable | None |
| Requests hooks | A dictionary of callables on a request or a session | Callable | None |
| `aiohttp` client tracing | Signals of a `TraceConfig` | Asynchronous callables with a fixed signature | None |
| Loguru | `logger.add(sink)` | A callable, a file, a stream, or a handler | Depend on the kind of sink |
| OpenTelemetry SDK | Span processors and exporters | Interfaces | Shutdown and flush |
| Provsnap | The sink argument of the network client | A callable that takes one event | None |

Provsnap sits with the HTTP clients and Loguru: the network code calls a function and knows nothing of the destination.
The people who read the journal are users who must show what a run requested, reviewers who check provsnap's politeness, and providers who ask what a client did.
This record changes none of what they read, only how it reaches the file.

## Considered Options

1. A sink callable passed in by the caller, with no new port (chosen).
2. A seventh port for the journal, a `Protocol` in `src/provsnap/_ports.py` with its own fake and contract suite.
3. Events sent through Python's standard logging, on a provsnap logger, with a handler that writes the journal file.
4. The network code writing the journal file itself.

## Decision Outcome

We chose option 1.
A callable lets the network milestone stand on its own: its tests pass a sink that appends to a list, read the list, and compare it with the fault server's arrival log.
The network code imports nothing of the store, and the store's sink needs nothing of the network code but the event types.
No port is added, so no fake or contract suite is added with it, and the six ports of [ADR 0008](0008-pure-core-behind-six-ports.md) stay as they are.
The events stay typed values all the way to the sink, and the journal never passes through a logging configuration that a user, or another library, may have changed.

Option 2 would give the journal a named place in the architecture, at the cost of a port whose only operation is "take this event", and a contract suite with little to check.
Option 3 would make the journal depend on logging configuration that provsnap, as a library, should not touch, and would pass events as records rather than as typed values.
Option 4 would make the network depend on the store, and could not be built in M2a, before the store exists.

### Rules

- Every event that the network edge records is handed to a sink: a callable that takes one event and that the code building the network client passes in.
- The sink is not a port: `src/provsnap/_ports.py` declares the six ports of [ADR 0008](0008-pure-core-behind-six-ports.md) and no other.
- For the network edge's events, this record makes an exception to the rule of [ADR 0008](0008-pure-core-behind-six-ports.md) that every effect sits behind one of its six ports.
- In the network milestone's design, `src/provsnap/_net/events.py` defines the events and the type of the sink, and each event is a strict, frozen model ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).
- The network code never writes the run journal file.
  The sink that the store provides writes it, at the path that [ADR 0037](0037-store-and-catalog-consistency.md) sets.
- The tests of the network edge pass a sink that appends each event to a list; the design keeps it in `tests/fakes/`.
- A URL appears in an event only in redacted form ([ADR 0033](0033-network-politeness.md), [ADR 0065](0065-redacting-http-library-log-records.md)).

### Consequences

- Good: the network milestone is tested end to end before the journal file exists, and its tests check the events against the fault server's log.
- Good: the network code and the store stay independent, joined only by the event types and one callable passed where a run is composed.
- Good: a test, or any later consumer, can observe a run's events by passing its own callable.
- Bad: the seam carries no lifecycle.
  Flushing and closing the journal file, and what happens when the file cannot be written, belong to the sink that the store provides, so the store milestone must settle them.
- Bad: a reader looking for the journal in the list of ports of [ADR 0008](0008-pure-core-behind-six-ports.md) does not find it there; this record is where the seam is written down.
- Neutral: [ADR 0008](0008-pure-core-behind-six-ports.md) says that every effect sits behind one of its six ports, and the journal file is written through the sink instead.
  The purity of `src/provsnap/_core/`, which that record's guards enforce, is unaffected, because the core never sees the sink.
- Risk: a sink that blocks, or one that raises, could slow or break the network code that calls it.
  A slow sink would show as delays in the events' own times, and a raising one as a failed run; the store milestone settles how its sink avoids both.

### Confirmation

- Nothing checks these rules yet: `src/provsnap/_net/` and `src/provsnap/_ports.py` do not exist on `dev`.
- The network milestone, M2a, brings the list-backed sink in `tests/fakes/`, and the journal-completeness test of [ADR 0033](0033-network-politeness.md) compares the events with the fault server's arrival log.
- The interrupt test of [ADR 0009](0009-anyio-for-concurrency.md) expects the last event of an interrupted run to be the closing event.
- The store milestone, M2b, brings the sink that writes `runs/<run_id>/run.jsonl`, and repeats the comparison on the file.
- No test checks that `src/provsnap/_ports.py` declares exactly six ports; review of each batch does.

## Pros and Cons of the Options

### A Sink Callable, Not a New Port

The caller passes a callable, and the network code hands it each event.

- Good, because the network milestone can be built and tested before the store.
- Good, because the network code does not depend on the store.
- Good, because it adds no port, fake, or contract suite.
- Bad, because the seam has no lifecycle, so flushing, closing, and write failures are left to the sink.
- Bad, because the journal is not visible in the list of ports.

### A Seventh Port for the Journal

A `Protocol` in `src/provsnap/_ports.py`, implemented by the store and by a fake, with a shared contract suite.

- Good, because the journal would have a named place among the ports, with lifecycle methods if it needs them.
- Good, because the contract suite would hold the fake and the file to the same behavior.
- Bad, because its only operation would be to take one event, so the suite would have little to check.
- Bad, because it adds a port to the list that [ADR 0008](0008-pure-core-behind-six-ports.md) settled, for one seam.

### Events Through Standard Logging

The network code logs each event on a provsnap logger, and a handler writes the journal file.

- Good, because users know Python's logging, and could route the events wherever they like.
- Bad, because provsnap, as a library, should not configure handlers, and a user's configuration or another library could change where the events go.
- Bad, because events would travel as log records, not as typed values, and a filter on the way could change them.

### The Network Code Writing the File

The client opens `runs/<run_id>/run.jsonl` itself and appends each event.

- Good, because there is no seam to design.
- Bad, because the network code would depend on the store's layout.
- Bad, because the network milestone, which comes before the store, could not build it.

## Open Questions and Further Research

- What does the network code do when the sink raises, for example when the disk fills while the journal is written?
  [ADR 0037](0037-store-and-catalog-consistency.md) makes running out of space a store error, exit 7, but whether the run stops at once or the event is lost is for the store milestone to settle (research priority: medium).
- Does the store's sink write on the event loop's thread, or hand events to a worker thread, given the rule of [ADR 0009](0009-anyio-for-concurrency.md) that blocking work runs in worker threads?
  A measurement of a large run's write load would show whether a write per event blocks the loop for long (research priority: medium).
- When several clients in one run share one sink, from different event loops or threads, how are their lines ordered in the file?
  Each client numbers its own events, and the store milestone decides how the file keeps them apart (research priority: low).
- Should the public API ever accept a sink from users, for progress reports or their own logs?
  [ADR 0011](0011-public-api-shape.md) does not offer one, and a user study would tell us whether anyone needs it (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record makes an exception to a rule of ADR 0008 without editing it.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the six ports, which this record leaves at six, and whose rule that every effect sits behind a port it makes an exception to for the network's events.
- [ADR 0009](0009-anyio-for-concurrency.md): the closing journal event of an interrupted run, and the rule for blocking work.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict, frozen models that the events are.
- [ADR 0011](0011-public-api-shape.md): the public API, which offers no sink.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the trust source and the proxy host that the journal records.
- [ADR 0033](0033-network-politeness.md): the journal's lines, and the fault server's log as the independent witness.
- [ADR 0037](0037-store-and-catalog-consistency.md): the journal file, which the store's sink writes.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the order of the network and store milestones, which this seam follows.
- [ADR 0065](0065-redacting-http-library-log-records.md): the redaction of URLs, in events and in the library's log records.

## References

1. [Event Hooks](https://www.python-httpx.org/advanced/event-hooks/).
   Encode, HTTPX documentation.
   Accessed 2026-11-30.
2. [Advanced Usage](https://requests.readthedocs.io/en/latest/user/advanced/), section "Event Hooks".
   Requests contributors, Requests documentation.
   Accessed 2026-11-30.
3. [Tracing Reference](https://docs.aiohttp.org/en/stable/tracing_reference.html).
   aio-libs, aiohttp documentation.
   Accessed 2026-11-30.
4. [`loguru.logger`](https://loguru.readthedocs.io/en/stable/api/logger.html).
   Delgan, Loguru documentation.
   Accessed 2026-11-30.
5. [Tracing SDK](https://opentelemetry.io/docs/specs/otel/trace/sdk/).
   OpenTelemetry specification.
   Accessed 2026-11-30.
6. [Logging HOWTO](https://docs.python.org/3/howto/logging.html), section "Configuring Logging for a Library".
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
7. [Callables](https://typing.python.org/en/latest/spec/callables.html), section "Callback protocols".
   Python typing specification.
   Accessed 2026-11-30.
