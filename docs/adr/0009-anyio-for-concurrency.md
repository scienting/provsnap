# ADR 0009: Concurrency Through AnyIO, and the Async Runtime Contract

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We build provsnap's async engine on `anyio`, with task groups, cancel scopes, deadlines, and worker threads for blocking work.
The synchronous public functions drive the engine through an `anyio` blocking portal, which runs a private event loop in a worker thread, so they work in scripts and inside Jupyter.
In our prototypes, calls through the portal handled Ctrl-C correctly on Python 3.12 and 3.15.
Around that bridge, a fixed contract governs reentrant calls, exception groups, worker threads, back-pressure, cleanup, and the supported event loop.
We chose `anyio` because its cancellation model and thread bridge stopped runs promptly after Ctrl-C or a deadline in our prototypes, and because the HTTP client already depends on it.

## Context and Problem Statement

Provsnap fetches many files and pages from several hosts at once, each under its own rate limit.
A run must stop cleanly when a deadline passes or the user presses Ctrl-C, without promoting a partial file into the store.
Much of that work blocks: hashing, decompression, SQLite queries, and Parquet writes.
The public API must also work from plain scripts and from Jupyter, where an event loop is already running.
The [IPython documentation](https://ipython.readthedocs.io/en/stable/interactive/autoawait.html) states that in a notebook, with `ipykernel`, the asyncio event loop "is always running", and the [Python documentation](https://docs.python.org/3/library/asyncio-runner.html) states that `asyncio.run` "cannot be called when another asyncio event loop is running in the same thread".
One library could serve both the engine and the HTTP client, because `httpx2` is itself built on `anyio`, according to its [package page](https://pypi.org/project/httpx2/).

Prototypes on 2026-11-27 showed two hazards:

- A hand-rolled bridge, with an event loop in a thread and the caller waiting in `Thread.join()`, let Ctrl-C reach the caller while the engine kept running.
  On Python 3.12.16 the interrupted `join()` also marked the live thread as stopped.
  Python 3.15.2 behaved correctly.
  The blocking portal of `anyio`, waiting on its future and canceling it on `KeyboardInterrupt`, ended a three-second task after 0.36 seconds, with its cleanup run, on both interpreters.
- Blocking worker threads delayed cancellation.
  A cancel scope with a 0.2-second deadline returned only after 1.01 seconds while a worker thread was busy, and after 0.20 seconds when the thread polled `anyio.from_thread.check_cancelled()`.

The same prototypes showed two smaller facts that the contract must handle.
Calling the portal from its own event-loop thread raises `RuntimeError`, and a task group with two failing children raises an `ExceptionGroup`, which would otherwise cross the public API as an untyped error.

## Decision Drivers

- Ctrl-C and deadlines stop a run promptly and run its cleanup, on Python 3.12 through 3.15.
- The synchronous API works in scripts and inside a running Jupyter kernel.
- Blocking work cannot make a run uninterruptible.
- Memory in flight stays bounded, whatever the size of a selection.
- Errors that cross the public API are typed, never bare exception groups.
- One concurrency library serves the engine and the HTTP client.
- The concurrency code stays small enough to test exhaustively.

## Prior Art and Market

Nathaniel Smith's essay [Notes on structured concurrency](https://vorpus.org/blog/notes-on-structured-concurrency-or-go-statement-considered-harmful/) (2018) argues that task spawning without a scope breaks function abstraction, because "whenever you call a function, it might or might not spawn some background task".
His alternative, the nursery, guarantees that "the nursery block doesn't exit until all the tasks inside it have exited", and that a child's exception is raised again in the parent.
His earlier essay [Timeouts and cancellation for humans](https://vorpus.org/blog/timeouts-and-cancellation-for-humans/) (2018) introduces cancel scopes, which can "shield" their contents from outside cancellation, and contrasts them with "asyncio's current task-oriented, edge-triggered cancellation".
[Trio](https://trio.readthedocs.io/en/stable/) implements these ideas with "an obsessive focus on usability and correctness"; its latest release is 0.35.0, of 2026-10-31.

Python adopted part of that design: the standard library has had [`asyncio.TaskGroup`](https://docs.python.org/3/library/asyncio-task.html) since Python 3.11, where "All tasks are awaited when the context manager exits" and failures "are combined in an `ExceptionGroup`", along with `asyncio.timeout`.
Exception groups themselves come from [PEP 654](https://peps.python.org/pep-0654/), whose main motivation was "Implementing a better task spawning API in asyncio, inspired by Trio nurseries".
`asyncio` cancellation remains edge-triggered and can be refused: the `asyncio` documentation says that `Task.cancel()` does not guarantee that the task is canceled.
For threads, the standard library's bridge is `asyncio.run_coroutine_threadsafe`, which returns "a `concurrent.futures.Future` to wait for the result from another OS thread".

[AnyIO](https://anyio.readthedocs.io/en/stable/index.html) "works on top of either asyncio or Trio" and "implements Trio-like structured concurrency (SC) on top of asyncio".
Its [cancellation documentation](https://anyio.readthedocs.io/en/stable/cancellation.html) says it follows Trio's model, where tasks in a cancel scope or task group use "*level cancellation*", while "Asyncio employs a type of cancellation called *edge cancellation*".
Shielded scopes exist for "performing shutdown procedures on asynchronous resources".

The [thread documentation](https://anyio.readthedocs.io/en/stable/threads.html) of anyio describes the two features we rely on.
`start_blocking_portal()` launches "a new event loop in its own dedicated thread" and returns "a `Future` object that you can wait on".
A task waiting on a worker thread is shielded from cancellation by default, which is consistent with the 1.01-second delay our prototype measured.
The same page notes that "there is no mechanism in Python to cancel code running in a thread", so anyio lets the thread "voluntarily check" whether the host task's scope has been canceled by calling `from_thread.check_cancelled()`.

[Memory object streams](https://anyio.readthedocs.io/en/stable/streams.html) in anyio have a settable buffer size, and "send() will block until there's another task that calls receive()", which gives back-pressure.
For tests, the [anyio pytest plugin](https://anyio.readthedocs.io/en/stable/testing.html) runs a test "on all supported backends".
The current anyio release is [4.16.0](https://pypi.org/project/anyio/), of 2026-11-01.

One alternative to anyio is plain threads: a [`ThreadPoolExecutor`](https://docs.python.org/3/library/concurrent.futures.html) gives a pool of threads with no event loop.
Its futures cannot stop a running call: `Future.cancel()` returns `False` "If the call is currently being executed", and `shutdown(cancel_futures=True)` leaves running futures alone.
Rate limiting across many hosts, streamed downloads, and deadlines would all have to be written on top.

A second alternative works inside the kernel's loop: the common workaround for a running loop in Jupyter, [nest_asyncio](https://github.com/erdewit/nest_asyncio), "patches asyncio to allow nested use of `asyncio.run`"; its repository was archived on 2024-03-06.
A private loop in its own thread, which the blocking portal provides, avoids patching the kernel's loop.

A third design keeps two clients: HTTPX "offers a standard synchronous API by default, but also gives you the option of an async client", according to its [async documentation](https://www.python-httpx.org/async/), and it provides that client as a separate `AsyncClient` class.
That design keeps two implementations; ours keeps one async engine and a thin synchronous layer over it ([ADR 0011](0011-public-api-shape.md)).

| Option | Structured concurrency | Cancellation | Thread bridge | Works in Jupyter | Extra dependency |
| --- | --- | --- | --- | --- | --- |
| `anyio` with a blocking portal | Task groups | Level-triggered cancel scopes, shielding | `to_thread`, `from_thread.check_cancelled`, `start_blocking_portal` | Yes, private loop in a thread | None beyond what `httpx2` needs |
| `asyncio` alone | `TaskGroup` (3.11 and later) | Edge-triggered; a task can refuse | `to_thread`, `run_coroutine_threadsafe` | Only with a hand-rolled thread | None |
| `trio` | Nurseries | Level-triggered cancel scopes | Not surveyed | Not surveyed; IPython's [`autoawait`](https://ipython.readthedocs.io/en/stable/interactive/autoawait.html) has experimental trio integration | `trio` |
| Threads and `concurrent.futures` | None | Running calls cannot be canceled | Native | Yes | None |
| nest_asyncio | None added | asyncio's | None | Patches the running loop; archived | `nest_asyncio` |

Which option fits depends on who calls provsnap: we expect most users to call it from scripts and notebooks, which is why the synchronous API exists.
We expect companies running provsnap in continuous integration (CI) to care that an interrupt ends a job with exit code 130 and leaves no half-written store ([ADR 0013](0013-exit-codes-and-error-model.md)), and that a deadline stops a run promptly.

## Considered Options

1. `anyio`, with a blocking portal per synchronous call and a written runtime contract (chosen).
2. A hand-rolled thread and event loop for the synchronous API.
3. The standard library's `asyncio` alone, with `TaskGroup` and `asyncio.timeout`.
4. An async-only public API.

## Decision Outcome

We chose option 1.
In our prototypes it met the Ctrl-C part of the first decision driver on both Python 3.12 and 3.15, where the hand-rolled bridge failed on 3.12.
Its level-triggered cancellation, shielded cleanup, and cooperative cancellation of worker threads bound the time from a deadline to a stop.
It adds no library beyond those the HTTP client already brings.
The contract below turns the prototypes' hazards into rules.

### Rules

- The async engine is built on `anyio`: task groups for concurrency, cancel scopes for cancellation, `anyio.fail_after` for deadlines, and `anyio.to_thread` for blocking work such as SQLite, Parquet writes, and large-file normalization.
- The synchronous public functions drive the engine through a `BlockingPortal` from `anyio`, which runs a private event loop in a worker thread, so they also work inside Jupyter.
  Each call starts its own portal with `start_blocking_portal`, waits on the future, cancels it on `KeyboardInterrupt`, waits a bounded time for cleanup, and re-raises.
  It never calls `Thread.join()`.
  Rate-limiter state is shared by the whole process, not held per portal ([ADR 0033](0033-network-politeness.md)).
- A synchronous call made from one of provsnap's own event-loop threads raises a typed usage error that points to the async API, `provsnap.aio`.
- At the engine boundary, an `ExceptionGroup` becomes one typed error, chosen by a fixed precedence (integrity, license, upstream, store, internal), with the group kept as its `__cause__`.
- Every worker-thread call is short or polls `check_cancelled()`.
  SQLite queries poll through a progress handler.
- Work reaches a fixed pool of workers through bounded memory object streams, never as one task per item, so the memory in flight is bounded by the worker count times the batch size.
  The event loop only moves bytes.
  Hashing, decompression, the parsing of large JSON responses, file writes, Parquet writes, and SQLite all run in worker threads.
- Cleanup runs in shielded scopes with timeouts.
- The supported event loop is `asyncio`.
  The network and engine tests also run on `trio`, through the pytest plugin that `anyio` provides.

### Consequences

- Good: in our prototypes, Ctrl-C behaved the same on Python 3.12 and 3.15: the run stopped, cleanup ran, and the interrupt propagated.
- Good: one concurrency library serves both the engine and the HTTP client.
- Good: errors that cross the public API are typed, never bare exception groups.
- Good: memory in flight does not grow with the number of items, because work is fed through bounded memory object streams to a fixed pool.
- Bad: the worker-thread rules keep a run interruptible during long blocking work, at the cost of splitting that work into chunks.
- Bad: each synchronous call starts a thread and an event loop, which costs time on every call.
- Bad: the `*args` APIs of `anyio` hide argument types from `ty`, which [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md) covers with a rule and a test.
- Risk: the precedence rule picks one error from a group, so a second, unrelated failure is visible only in `__cause__`.
  We would notice it if users report errors whose `__cause__` holds the real problem.
- Risk: `trio` is tested, not supported, so a user who runs `provsnap.aio` under `trio` relies on tests, not on a promise.

### Confirmation

- A subprocess test sends `SIGINT` mid-run and expects exit 130, a closing journal event, no promoted partial file, and no surviving thread, on Python 3.12 and 3.15.
- Tests cover reentrant calls (a synchronous call on a provsnap loop thread raises the typed usage error), exception-group conversion by precedence, and cancellation latency under a blocking worker.
- `tests/_guards/anyio_arguments.py` enforces the argument rule of [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md).
- The bridge and the rules land in M2, and the engine first uses them in M3a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
  Until then, no test checks this contract.

## Pros and Cons of the Options

### AnyIO with a Blocking Portal

One async engine on `anyio`, which the synchronous API calls through `start_blocking_portal`, one portal per call.

- Good, because the prototype stopped a three-second task in 0.36 seconds, with cleanup, on Python 3.12 and 3.15.
- Good, because `check_cancelled()` brought cancellation latency under a busy worker from 1.01 seconds to 0.20 seconds.
- Good, because the portal runs its own loop in its own thread, so it does not touch a Jupyter kernel's loop.
- Good, because `httpx2` already depends on `anyio`.
- Bad, because the `*args` APIs of `anyio` need a typing rule.
- Bad, because a portal per call adds thread and loop start-up to every synchronous call.

### A Hand-Rolled Thread and Event Loop for the Synchronous API

`asyncio.run` in a `threading.Thread`, with the caller in `join()`.

- Good, because it needs nothing beyond the standard library.
- Bad, because the prototype above showed it mishandling Ctrl-C on Python 3.12: the engine kept running and the thread was reported as stopped.
- Bad, because we would own the cancellation and cleanup logic that the portal already provides.

### The Standard Library's `asyncio` Alone

`TaskGroup` and `asyncio.timeout`, with `asyncio.to_thread` for blocking work.

- Good, because it needs no extra dependency.
- Bad, because its cancellation is edge-triggered and a task can refuse it, its bridging to threads has no counterpart to `check_cancelled()`, and the synchronous bridge would be hand-rolled.
- Neutral, because `anyio` provides structured concurrency, cancel scopes, and thread offload, and `httpx2` already depends on it, so removing `anyio` from provsnap would not remove it from the environment.

### An Async-Only Public API

Only coroutines, with callers bringing their own loop.

- Good, because there is no bridge to get wrong.
- Bad, because it would drop users who call provsnap from scripts and notebooks.
- Bad, because a notebook user would still need top-level `await`, which works only on the kernel's own loop.

## Open Questions and Further Research

- Why did an interrupted `Thread.join()` on Python 3.12.16 mark a live thread as stopped, while 3.15.2 did not?
  We have not confirmed the cause.
  One candidate is the exception path that CPython added to `Thread._wait_for_tstate_lock()` in [issue 89437](https://github.com/python/cpython/issues/89437), although that issue describes a hang, not this behavior.
  The answer does not change the decision, since we never call `join()`; it tells us whether other `threading` waits are affected.
  (research priority: low)
- What does one portal per call cost?
  A benchmark of `start_blocking_portal` start-up against a long-lived portal, on 3.12 and 3.15, would say whether many small synchronous calls, such as a loop over `verify`, need a shared portal.
  A shared portal would change the rule for reentrant calls, so its cost deserves a measurement before 0.1.
  (research priority: medium)
- Should `trio` become supported rather than tested?
  The cost is a second backend in every support question, and the benefit goes to users of trio-based applications.
  A survey of how many scientific Python users run trio would decide it.
  (research priority: low)
- How should a user see the errors that the precedence rule hides?
  We could log every member of the group in the run journal, or add them to the typed error's message.
  A small usability test with CI logs would show which is read.
  (research priority: low)
- Does the blocking portal behave in every notebook frontend we expect, such as JupyterLab, VS Code notebooks, and Google Colab?
  We have prototype evidence only for a plain script, on Python 3.12 and 3.15.
  A test matrix over those frontends, including Ctrl-C through the kernel's interrupt button, would settle it.
  (research priority: high)

## Related Decisions

- [ADR 0011](0011-public-api-shape.md): the synchronous functions and `provsnap.aio`.
- [ADR 0013](0013-exit-codes-and-error-model.md): the typed errors and exit 130 for an interrupt.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the HTTP client built on `anyio`, with deadlines set by `anyio.fail_after`.
- [ADR 0033](0033-network-politeness.md): the process-wide rate limiter.
- [ADR 0037](0037-store-and-catalog-consistency.md): SQLite in worker threads, and no promoted partial files.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the rule for the `*args` APIs of `anyio`.

## References

1. [IPython: Asynchronous in REPL: Autoawait](https://ipython.readthedocs.io/en/stable/interactive/autoawait.html).
   IPython Development Team, IPython 9.0.0.
   Accessed 2026-11-28.
2. [asyncio Runners](https://docs.python.org/3/library/asyncio-runner.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-11-28.
3. [httpx2 on PyPI](https://pypi.org/project/httpx2/).
   Pydantic Services Inc., version 2.16.2.
   Accessed 2026-11-28.
4. [Notes on structured concurrency, or: Go statement considered harmful](https://vorpus.org/blog/notes-on-structured-concurrency-or-go-statement-considered-harmful/).
   Nathaniel J.
   Smith, 2018-04-25.
   Accessed 2026-11-28.
5. [Timeouts and cancellation for humans](https://vorpus.org/blog/timeouts-and-cancellation-for-humans/).
   Nathaniel J.
   Smith, 2018-01-11.
   Accessed 2026-11-28.
6. [Trio documentation](https://trio.readthedocs.io/en/stable/).
   Trio project, release 0.35.0.
   Accessed 2026-11-28.
7. [Coroutines and Tasks](https://docs.python.org/3/library/asyncio-task.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-11-28.
8. [PEP 654: Exception Groups and except*](https://peps.python.org/pep-0654/).
   Irit Katriel, Yury Selivanov, Guido van Rossum; Python 3.11.
   Accessed 2026-11-28.
9. [AnyIO documentation](https://anyio.readthedocs.io/en/stable/index.html).
   AnyIO project, stable docs.
   Accessed 2026-11-28.
10. [AnyIO: Cancellation and timeouts](https://anyio.readthedocs.io/en/stable/cancellation.html).
    AnyIO project, stable docs.
    Accessed 2026-11-28.
11. [AnyIO: Working with threads](https://anyio.readthedocs.io/en/stable/threads.html).
    AnyIO project, stable docs.
    Accessed 2026-11-28.
12. [AnyIO: Streams](https://anyio.readthedocs.io/en/stable/streams.html).
    AnyIO project, stable docs.
    Accessed 2026-11-28.
13. [AnyIO: Testing with AnyIO](https://anyio.readthedocs.io/en/stable/testing.html).
    AnyIO project, stable docs.
    Accessed 2026-11-28.
14. [anyio on PyPI](https://pypi.org/project/anyio/).
    Python Package Index, version 4.16.0.
    Accessed 2026-11-28.
15. [concurrent.futures](https://docs.python.org/3/library/concurrent.futures.html).
    Python Software Foundation, Python 3 documentation.
    Accessed 2026-11-28.
16. [nest_asyncio](https://github.com/erdewit/nest_asyncio).
    Ewald de Wit, archived 2024-03-06.
    Accessed 2026-11-28.
17. [HTTPX: Async Support](https://www.python-httpx.org/async/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
18. [Race condition in Thread._wait_for_tstate_lock() (CPython issue 89437, bpo-45274)](https://github.com/python/cpython/issues/89437).
    CPython issue tracker, 2021.
    Accessed 2026-11-28.
