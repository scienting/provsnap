# ADR 0079: Each Run's Journal Is a Header Line and Then One Event Per Line, Fed Through a Queue of 10,000 Events, and Linked from Its Snapshot

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

Each run writes one journal file, `runs/<run_id>/run.jsonl`, whose first line names the journal's format version, the run ID, and provsnap's version, and whose every later line is one event of the network edge.
The sink of [ADR 0066](0066-network-events-through-an-injected-sink.md) puts each event on a memory queue bounded at 10,000 events, and a full queue fails the run with `store.io_failed`, so that no line is lost without the run failing.
Each successful run of a snapshot is linked from the snapshot's directory by a hard link, `snapshots/<snapshot_id>/runs/<run_id>.jsonl`.
How the sink and its writer behave, and the rule of one network client per journal, are new rules that this record proposes for approval with the store milestone's review batch; the rest transcribes decisions we have made.

## Context and Problem Statement

[ADR 0033](0033-network-politeness.md) makes the run journal the evidence of provsnap's politeness: one line for each attempt, redirect hop, and wait, checked in tests against the fault server's own arrival log.
[ADR 0037](0037-store-and-catalog-consistency.md) puts it at `runs/<run_id>/run.jsonl`, one per run, and has a successful run link it from its snapshot's directory, because a failed run has no snapshot ID and is where the journal matters most.
[ADR 0066](0066-network-events-through-an-injected-sink.md) carries the events from the network code to the journal through a sink, a plain callable that the code building the network client passes in, and leaves the journal's lifecycle to the store milestone, M2b.
It names three questions for that milestone.
What happens when the sink raises, for example when the disk fills?
Does the sink write on the event loop's thread, or hand the events to a worker thread?
And how does the file keep apart the lines of several clients that share one sink, since each client numbers only its own events?
It also names the risk that a sink which blocks or raises could slow or break the network code that calls it.

Three more facts bear on the file.
[ADR 0009](0009-anyio-for-concurrency.md) runs blocking work, file writes among it, in worker threads, bounds the memory in flight with bounded memory streams, and expects an interrupted run's journal to end with a closing event.
A file read years later must say what it is, because the event types may change between provsnap versions while old journals stay on disk.
And a snapshot can be locked again: a later run of the same recipe can produce the same snapshot ID, so a snapshot's directory may need the journals of several runs, while one run's journal belongs to one run.

So the question this record answers is what the journal file holds, how events reach it without blocking or breaking the network code, and how a snapshot refers to it.

## Decision Drivers

- A reader of a journal knows its format, its run, and the provsnap version that wrote it, from the file alone.
- The network code that calls the sink is never blocked and never sees an exception from it.
- No event is lost without the run failing, because the journal is the evidence of politeness ([ADR 0033](0033-network-politeness.md)).
- The memory that the journal holds stays bounded however slowly the disk writes ([ADR 0009](0009-anyio-for-concurrency.md)).
- Writing the journal costs the event loop no blocking call, and costs a large run no sync per event.
- An interrupted run's journal still ends with the client's closing event.
- A failed run's journal stays where it can be read, and a successful run's journal is reachable from its snapshot.

## Prior Art and Market

Append-only logs that tools keep beside their data take several shapes.

- **Git's log of ref updates:** `git update-ref` appends a line to `$GIT_DIR/logs/<ref>` for each change of a ref, formatted as `oldsha1 SP newsha1 SP committer LF` ([`git-update-ref`](https://git-scm.com/docs/git-update-ref)).
  The file is one line per event, with no line that names its format.
- **Git's index:** A binary file, which begins with "A 12-byte header" that holds a 4-byte signature, `DIRC`, and then a 4-byte version number ([`gitformat-index`](https://git-scm.com/docs/gitformat-index)).
  Of that number, the manual says "The current supported versions are 2, 3 and 4".
  A reader learns the format from the file's first bytes.
- **Nix's build logs:** `nix log` looks for build logs in the directory `/nix/var/log/nix/drvs`, "which contains logs for locally built derivations", one per derivation and apart from the build's outputs ([`nix log`](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-log)).

Tools differ most in what they do when the writer cannot keep up.

- **Systemd's journal:** When a service logs more than `RateLimitBurst=` messages within `RateLimitIntervalSec=`, "all further messages within the interval are dropped until the interval is over" ([`journald.conf(5)`](https://man7.org/linux/man-pages/man5/journald.conf.5.html)).
  Then "A message about the number of dropped messages is generated", and the default limit is 10,000 messages in 30 seconds.
- **Python's logging:** `QueueHandler` puts each record on its queue with `put_nowait`, which raises when a bounded queue is full, and `emit` then calls `handleError` ([CPython `logging/handlers.py`](https://github.com/python/cpython/blob/3.12/Lib/logging/handlers.py)).
  The documentation of `handleError` says that "If `raiseExceptions` is false, exceptions get silently ignored" and that this "is what is mostly wanted for a logging system"; by default it writes the error to standard error and goes on ([CPython `logging/__init__.py`](https://github.com/python/cpython/blob/3.12/Lib/logging/__init__.py)).
- **AnyIO's memory object streams:** a stream's buffer holds `max_buffer_size` items "until `send()` starts blocking", and `send_nowait` raises `WouldBlock` "if the buffer is full and there are no tasks waiting to receive" ([`anyio` 4.16.0](https://pypi.org/project/anyio/4.16.0/)).
- **The OpenTelemetry SDK:** its span processors and exporters each have methods to shut down and to flush ([OpenTelemetry tracing SDK](https://opentelemetry.io/docs/specs/otel/trace/sdk/)), so the lifecycle lives in the interface, where [ADR 0066](0066-network-events-through-an-injected-sink.md) left it to the store's sink.

| Tool | One file per | States its format at the start | When the writer cannot keep up |
| --- | --- | --- | --- |
| Git's log of ref updates | Ref | No | Not stated in the cited manual |
| Git's index | Repository | Yes: a signature, then a version number | Not applicable |
| Nix's build logs | Derivation | Not stated in the cited manual | Not stated in the cited manual |
| Systemd's journal | Not applicable | Not applicable | Drops messages past a rate, and logs how many it dropped |
| Python's `QueueHandler` | The handler's choice | Not applicable | The record is lost, and the error is reported or ignored |
| Provsnap | Run | Yes, a first line with the format version, the run ID, and provsnap's version | The run fails with `store.io_failed` |

The logging tools above treat a lost line as tolerable.
Provsnap's journal serves users who must show what a run requested and the providers who ask what a client did, so a lost line is a failed run.

## Considered Options

1. A file per run with a first line that names it, fed from a queue of 10,000 events whose overflow fails the run, written in short batches, and hard-linked from each successful snapshot (chosen).
2. An unbounded queue, so that no event is ever refused.
3. A bounded queue whose sender waits while it is full.
4. A bounded queue that drops the events it cannot hold and counts them, as logging systems do.
5. A write for each event, made by the sink on the event loop.
6. Several clients in one journal, each line marked with its client's number.
7. A copy or a symbolic link of the journal in the snapshot's directory, rather than a hard link.

## Decision Outcome

We chose option 1.
The first line makes each journal self-describing, as Git's index is, while every later line stays one event, as Git's log of ref updates keeps one change to a line.
A bounded queue keeps the memory in flight bounded, as [ADR 0009](0009-anyio-for-concurrency.md) asks, and a sink that never waits and never raises removes the risk that [ADR 0066](0066-network-events-through-an-injected-sink.md) named.
Failing the run when the queue is full, rather than dropping lines as logging systems do, keeps the journal complete whenever a run succeeds.
One writer task that writes batches in worker threads keeps blocking writes off the event loop, as [ADR 0009](0009-anyio-for-concurrency.md) requires, without a sync per event.
A hard link gives a snapshot a second name for the journal's own file, which is read without following a link and stays if `runs/<run_id>/` is removed.

### Rules

#### Rules We Have Decided

- Each run writes one journal, `runs/<run_id>/run.jsonl`, under the run ID of [ADR 0078](0078-store-paths-location-and-run-id.md), and a failed run keeps its journal there ([ADR 0037](0037-store-and-catalog-consistency.md)).
- The journal's first line names the journal's format version, the run ID, and provsnap's version, as one JSON object of a strict, frozen model ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).
- Every later line is one event of the network edge, serialized in UTF-8 as the network's event types serialize it and ending in a newline, so that the same types read each line back.
- The network edge hands each event to the sink of [ADR 0066](0066-network-events-through-an-injected-sink.md), which the store provides where a run is composed; the network code never writes the file.
- The sink puts each event on a memory queue bounded at 10,000 events, a number that joins the store's numbers ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- When the queue is full, the run fails with `store.io_failed`, a store error with exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)), whose message names a journal that cannot keep up, so that no line is lost without the run failing.
- The journal records a URL only as the events carry it, in redacted form ([ADR 0033](0033-network-politeness.md), [ADR 0065](0065-redacting-http-library-log-records.md)), and adds no URL of its own.
- The writer closes the journal after the client's closing event, so that the journal's last line is the closing event whenever the client closed.
  It closes in a shielded scope ([ADR 0009](0009-anyio-for-concurrency.md)) bounded by 5 seconds, the time that a canceled run gives its connections to close ([ADR 0064](0064-politeness-numbers.md)).
- For each successful run of a snapshot, the snapshot's directory holds a hard link to that run's journal at `runs/<run_id>.jsonl`, made by the snapshot writer of [ADR 0082](0082-how-writers-build-a-lock.md).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- The sink never waits and never raises.
  It puts each event on the bounded queue on the event loop, where the network code calls it.
- When the queue is full, the sink records the overflow and drops that event and every later one, and the writer then fails the run with `store.io_failed`.
- One task of the run drains the queue in batches and writes each batch in one short worker-thread call, without a sync for each batch; it syncs and closes the file when the run closes.
- A write that fails, and an overflow, raise their store error from the writer's task, so that the run's task group cancels the rest of the run, and the error is ranked among the run's errors as [ADR 0070](0070-one-order-for-every-error-family.md) orders them.
- A journal serves one network client.
  The engine composes one client per run, which can serve every host the run needs, and a second client's opening event in one journal is a defect in provsnap, which fails the run with an internal error, exit 1.

### Consequences

- Good: a journal says what it is, which run wrote it, and with which provsnap version, even when it is read apart from its store.
- Good: the network code calls a sink that returns at once and never raises, so a slow disk never slows a request and a failing disk never breaks the client's own logic.
- Good: a successful run's journal is complete, since any lost line fails the run.
- Good: a snapshot's directory names each successful run's journal itself, not a path to it; in a probe on Linux, a hard link made through a directory descriptor raised the file's link count to 2.
- Bad: a disk that stalls long enough for 10,000 events to wait fails the run, where a logging system would drop lines and go on.
- Bad: a killed process loses the events still waiting in its queue, and since the writer syncs the journal only when the run closes, a power loss can also lose the lines that the operating system has not yet written.
- Bad: one client per journal binds the engine milestone, M3a, to compose one client per run.
- Risk: the journal is self-reported and not tamper-evident, so it is evidence for users and providers, not proof; in tests, the fault server's arrival log is the independent witness ([ADR 0033](0033-network-politeness.md)).

### Confirmation

- The store milestone's tests check these rules, those proposed for approval among them.
  `src/provsnap/_store/layout.py` makes the run ID, which `tests/unit/store/test_layout.py` tests, and `src/provsnap/_store/journal.py` holds the journal and its sink, which `tests/unit/store/test_journal_file.py` and `tests/unit/store/test_journal_sink.py` test.
  `tests/unit/store/test_journal_file.py` checks the journal's place under its run's directory and its modes, its strict first line, which a reader tells from an event by its schema alone, and that the queue holds 10,000 events.
  `tests/unit/store/test_journal_sink.py` checks that each event is one line as the events serialize it, in order, that the writer writes in batches and syncs once at the close, and that a failed run keeps its whole journal.
  It also checks that the sink never raises, and that a failed write or an overflow ends the run with its error from the writer's task, ranked as [ADR 0070](0070-one-order-for-every-error-family.md) orders a run's errors.
  It checks that a canceled run's journal ends with the client's closing event, and that the close is bounded on every way out of the run, a canceled one included.
  One of its tests composes a real network client over the fake transport and finds the file equal to what the client recorded.
  `tests/unit/test_guard_layering.py` and `tests/unit/test_conventions.py` check that no module of the network edge imports the store at run time, which keeps the network code from writing the file.
- `tests/fault/test_store_exit_scenario.py`, the store milestone's exit scenario, compares the journal file with the list-backed sink's events, event for event, and with the fault server's arrival log, request for request.
  It finds no half-open second of the file's events above the host's rate.
- `tests/unit/store/test_journal_sink.py` holds the writer while 10,001 events arrive, and expects the run to end with `store.io_failed` and the journal to hold no line after the overflow.
- `tests/unit/store/test_journal_sink.py` injects a failing write through the store's disk seam, and expects `store.no_space` or `store.io_failed`, exit 7.
- `tests/unit/store/test_journal_sink.py` sends a second client's opening event, and expects an internal error.
  No test checks yet that the engine composes one client per run, since the engine milestone composes the run.
- The interrupt test, `tests/fault/test_store_interrupt.py`, in a child process with a real store, expects the journal's last line to be the closing event.
- The canary sweep of the network milestone, `tests/fault/test_canary_sweep.py`, also searches the journal file for a planted secret in raw, percent-encoded, and base64 forms.
- `tests/unit/store/test_snapshots.py` links a run's journal into a snapshot's directory, removes `runs/<run_id>/`, and reads the journal through the link.
  `tests/storecheck/test_check.py` checks that the store checker accepts such a link once its run's directory is gone, and reports one that is not the run's journal.

## Pros and Cons of the Options

### A Header Line, a Bounded Queue That Fails the Run, Batched Writes, and a Hard Link

The rules above.

- Good, because the file describes itself, the memory stays bounded, and no line is lost without the run failing.
- Good, because the network code never waits on the disk and never sees an exception from the sink.
- Bad, because a disk that stalls long enough fails a run that would otherwise have succeeded.

### An Unbounded Queue

The sink appends to a queue with no bound, and the writer drains it.

- Good, because no event is ever refused.
- Bad, because the queue grows without limit while the disk stalls, against the bounded streams of [ADR 0009](0009-anyio-for-concurrency.md).

### A Bounded Queue Whose Sender Waits

The sink waits for room when the queue is full.

- Good, because no event is refused and the memory stays bounded.
- Bad, because the sink would block the network code that calls it, the risk that [ADR 0066](0066-network-events-through-an-injected-sink.md) named.

### A Bounded Queue That Drops and Counts

The sink drops the events it cannot hold and the writer records how many, as systemd's journal does.

- Good, because the run goes on.
- Bad, because a successful run's journal would be incomplete, and politeness could no longer be shown from it.

### A Write for Each Event on the Event Loop

The sink writes each event to the file as it arrives.

- Good, because there is no queue.
- Bad, because each write blocks the event loop, against [ADR 0009](0009-anyio-for-concurrency.md), and a failed write would raise into the network code.

### Several Clients in One Journal

The writer marks each line with the number of the client that produced it.

- Good, because a run could compose several clients.
- Bad, because each line would no longer be an event as the network's types serialize it, and one client already serves every host that a run needs.

### A Copy or a Symbolic Link in the Snapshot's Directory

The snapshot writer copies the journal, or links it symbolically.

- Good, because a copy stands alone, and a symbolic link costs nothing.
- Bad, because a copy doubles the disk a journal takes, and a symbolic link would have to be followed below the store's root, which the store refuses ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)), and breaks when `runs/<run_id>/` is removed.

## Open Questions and Further Research

- How many events does a large run produce per second, and how long can a disk stall before 10,000 of them wait?
  A measurement of the ChEMBL and PubChem runs on a loaded cluster filesystem would tell us whether the bound ever fails a run that should succeed (research priority: medium).
- Should the engine milestone add lines of its own, such as the run's outcome or a healed blob, and how does the first line's format version change when it does?
  The engine milestone's specification decides (research priority: low).
- Should a journal ever serve several clients, through a client number on each line or one file per client?
  This record proposes one client per journal; a run that needs two clients would reopen the question (research priority: low).
- Should the journal be made tamper-evident, for example by chaining a digest through its lines?
  The journal is self-reported today, and a user study of who checks journals would tell us whether that matters (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0009](0009-anyio-for-concurrency.md): worker threads for blocking work, bounded streams, shielded cleanup, and the closing event of an interrupted run.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict, frozen model of the first line.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store error and exit 1 for an internal one.
- [ADR 0033](0033-network-politeness.md): the journal as the evidence of politeness, and the fault server's log as its witness.
- [ADR 0037](0037-store-and-catalog-consistency.md): one journal per run under `runs/`, linked from a successful run's snapshot.
- [ADR 0064](0064-politeness-numbers.md): the 5 seconds that a canceled run gives its connections to close, which also bound the journal's closing.
- [ADR 0065](0065-redacting-http-library-log-records.md): the redaction of the URLs that events carry.
- [ADR 0066](0066-network-events-through-an-injected-sink.md): the sink, whose lifecycle and open questions this record settles.
- [ADR 0070](0070-one-order-for-every-error-family.md): the order in which the writer's error is ranked among a run's errors.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the journal's mode, and the refusal of links below the store's root.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the run ID, and the paths of the journal and its link.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store's numbers, and `gc`, which never removes a journal.
- [ADR 0082](0082-how-writers-build-a-lock.md): the snapshot writer, which makes each journal's hard link.

## References

1. [git-update-ref](https://git-scm.com/docs/git-update-ref), section "Logging Updates".
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
2. [gitformat-index](https://git-scm.com/docs/gitformat-index).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
3. [`nix log`](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-log).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-03.
4. [journald.conf(5)](https://man7.org/linux/man-pages/man5/journald.conf.5.html).
   The systemd project, systemd 260.5, read in the installed copy.
   Accessed 2026-12-03.
5. [`logging/handlers.py`](https://github.com/python/cpython/blob/3.12/Lib/logging/handlers.py).
   Python Software Foundation, CPython 3.12 branch, read in the installed copy of Python 3.12.16.
   Accessed 2026-12-03.
6. [`logging/__init__.py`](https://github.com/python/cpython/blob/3.12/Lib/logging/__init__.py).
   Python Software Foundation, CPython 3.12 branch, read in the installed copy of Python 3.12.16.
   Accessed 2026-12-03.
7. [`anyio` 4.16.0](https://pypi.org/project/anyio/4.16.0/).
   The AnyIO project, the modules `_core/_streams.py` and `streams/memory.py`, read in the installed package.
   Accessed 2026-12-03.
8. [Tracing SDK](https://opentelemetry.io/docs/specs/otel/trace/sdk/).
   OpenTelemetry specification.
   Accessed 2026-11-30.
