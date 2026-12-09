# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""In-memory fakes of provsnap's ports and seams, for tests.

ADR 0008 tests the code behind each port against fakes, never against mocks
of a library. Each fake implements the same interface as the real thing and
simulates nothing it does not need to.

- `blob_store`: `MemoryStorage`, what a store keeps from one run to the next,
  held in memory, whose `run` opens one run's `MemoryBlobStore`, a
  `BlobStore` that passes the port's contract suite (ADR 0037).
- `clock`: `FakeClock`, a `Clock` on virtual time that moves only when every
  participant of a scenario waits on it or has finished.
- `disk`: `MemoryDisk`, the store's disk seam held in memory, and
  `ScriptedDisk`, which records each call of any seam and can fail, hold,
  or stop one, as a full disk or a kill would.
- `partial`: `InMemoryPartial`, a download sink that holds the partial file
  in memory and stands for the store's promotion (ADR 0037).
- `sinks`: `ListSink`, an event sink that keeps the events in a list
  (ADR 0066).
- `stored_time`: `InMemoryStoredTime`, each limit group's stored time, the
  earliest time of its next request, held in memory in place of the host
  lock files (ADR 0063).
- `transport`: `FakeTransport`, a `Transport` that answers in memory from a
  scenario of the fault server, `fault.scenarios`, and logs what arrives in
  the server's own form.
"""
