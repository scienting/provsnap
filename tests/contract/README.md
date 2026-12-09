# Contract Tests

Suites that every implementation of a port must pass.
Each source adapter and each store implementation runs the same suite, against fakes and tiny release files, so implementations stay interchangeable and a new one proves itself by passing.

Network behavior is tested against a local server on loopback, never against a provider.

## The Transport Suite

`test_transport.py` holds the contract of the `Transport` port, and `conftest.py` lists in `TRANSPORTS` each implementation it runs against.
Every test runs once for each implementation, on asyncio and on trio.
Two are listed: the in-memory fake of `tests/fakes/transport.py`, and the real transport of `src/provsnap/_net/transport.py` on the fault server of `tests/fault/`.

A test opens the implementation for a scenario of the fault server and reads what arrived at the other end: the server's arrival log, or the fake's log of the same form.
The suite covers one exchange and nothing above it.
It checks refusals before connecting, the exact headers of a request, bodies handed on as served, and statuses passed through.
It also checks that no redirect is followed and no cookie returned, the typed errors, and a connection released on cancellation.

## The Blob Store Suite

`test_blob_store.py` holds the contract of the `BlobStore` port, and `HARNESSES` in the same file lists each implementation it runs against.
Every test runs once for each implementation, on asyncio and on trio.
The in-memory store of `tests/fakes/blob_store.py` is listed, and the real store joins it on a store in the test's own temporary directory.

Each implementation gives a harness, which opens the runs of one store, one after another or at once.
The harness also changes a blob's file as something outside the store could, as a changed byte, a cut, a removal, or a link or a directory in its place, and sets the free space of the store's disk.
A test reaches the store only through the port and the harness.

The suite checks what a lookup and a read trust, the second pass and the heal of a promotion, the checks of free space, and revalidation.
It also checks which partial files a run keeps for the next, and that an answer is applied to the download it is handed to and to no other.
Its negative tests name the exact class and code, and the digest or path that the message must name, since the two implementations word their messages apart.
Each implementation's own unit tests pin its whole messages, the fake's in `tests/unit/store/test_fake_blob_store.py`.

## The Command-Line Suite

`test_cli_contract.py` runs `python -m provsnap`, the same `main` as the `provsnap` command, in a child process, and checks its exit status and every byte it writes (ADR 0012).
Each child gets a new and empty home, state directory, and store location, and keeps the network guard.
The suite covers `--version`, help, and usage errors in text and as one JSON object, the printer's escapes of the threat model's fixtures in an argument, and a closed standard output.
It also checks that typer imports no part of rich, installs no exception hook, and answers no shell-completion request.
The commands' own cases join it with the commands.

## The Public API Suite

`test_public_api.py` compares the `__all__` of `provsnap`, `provsnap.aio`, and `provsnap.sources` with lists committed in the test, so no public name is added or removed without a change that shows it (ADR 0011).
It also checks that each coroutine form in `provsnap.aio` takes the parameters of its synchronous form in `provsnap`.

## The Adapter Suite

`test_adapter_suite.py` runs the adapter contract suite of `provsnap.testing` on the toy adapters of `adapters/`: `Toy`, which keeps every rule, and one adapter for each rule, each failing with that rule's violation alone.
It also checks the fake context and the scenario that the suite rests on, and compares `provsnap.testing.__all__` with a committed list.
`test_fixture_adapter.py` runs the suite on the fixture adapter, with the files of its shipped data as the answers.
Every test of a coroutine runs on asyncio and on trio.

## When It Runs

In `pixi run check` and `pixi run test`, in every test environment: Python 3.12 to 3.15, and Python 3.12 with the lowest supported dependency versions.
The network guard applies, and it allows loopback for the local server.

## Fixtures

Fixtures usually go in a `fixtures/` directory, but the rule covers every file under `tests/` that is neither a Python source nor a `README.md`, wherever it lives.
Each such file must be synthetic or come from a CC0 or public-domain source, and the root `REUSE.toml` must name its license as `CC0-1.0` or `LicenseRef-public-domain`, with patterns that match no Python source or README.
Code, docs, and the spec text are Apache-2.0; data is CC0-1.0 or public domain, so a fixture is never Apache-2.0.
`tests/unit/test_conventions.py` fails on an unannotated fixture, on any other license, and on a pattern that also covers test sources.

Recorded provider responses often quote text under other terms, such as noncommercial licenses.
Record only what an allowed license covers, or write a synthetic equivalent.
