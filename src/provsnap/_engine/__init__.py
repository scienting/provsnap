# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The engine: the runs of `lock`, `verify`, and the store's upkeep, and their parts.

ADR 0009 builds provsnap's engine on anyio and sets the contract that keeps
a run interruptible and bounded; ADR 0013 and ADR 0070 say which one error
a group of errors becomes; ADR 0089 says how a run composes its parts.

The async runtime:

- `bridge`: a synchronous call runs its work on a portal of its own, cancels
  it on Ctrl-C, and refuses to run on one of provsnap's own event-loop
  threads.
- `groups`: the one function that turns a group of errors into the one error
  to raise, by the order of ADR 0070.
- `pool`: a fixed number of workers fed through a bounded memory stream, and
  blocking steps run in a worker thread that polls for cancellation between
  them.

The parts of a run:

- `settings`: the settings, read from the environment that the caller
  passes and checked before the run starts.
- `inputs`: the descriptor walks that read the recipe, the files it names,
  and the lock given to `verify`, following no link.
- `discovery`: the built-in adapters and the plugins, found and checked.
- `context`: each adapter's context, bound to its own hosts, through which
  each response's bytes land in the store.
- `routing`: the transport that sends each origin served in the process to
  its own transport, and every other origin to the network.
- `fixture_server`: the in-process server of the fixture adapter's data.
- `tagging`: the license of each record, by the registry that provsnap
  ships.

The runs:

- `locking`: the `lock` run, from a recipe to a lock and a snapshot.
- `verifying`: the `verify` run, from a lock to its report.
- `upkeep`: `gc` and the rebuild of the store's catalog.
- `api`: the entry points that the public API, `provsnap` and
  `provsnap.aio`, and the command-line tool call.

Nothing here is public; `provsnap` and `provsnap.aio` export what is.
"""
