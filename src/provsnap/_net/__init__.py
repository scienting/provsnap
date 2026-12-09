# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The network edge: everything between an adapter's request and the bytes served.

It has two layers, so that all of it but one exchange with a server runs
alike over the real transport and the tests' in-memory fake, both behind the
`Transport` port of `provsnap._ports` (ADR 0008).

1. The exchange: `transport` sends one request to one allowlisted origin
   and hands back the status, the headers, and the body as served. It
   follows no redirect, retries nothing, waits for nothing, and decodes
   nothing, and it is the only module of provsnap that imports the HTTP
   library (ADR 0032).
2. The polite client: `client` wraps any transport and is one itself. It
   binds the allowlist, follows redirect hops by hand, admits each request
   through the limiter, retries, reacts to throttling, opens the circuit
   breaker, applies deadlines, counts requests against their ceilings, and
   records events (ADR 0033, ADR 0060, ADR 0062, ADR 0064).

The modules, each with the records it implements:

- `errors`: the typed errors of the edge, each in one family of the core
  (ADR 0013).
- `urls`: the URL parsers, for requests and for proxies, host matching, and
  the one redactor (ADR 0032, ADR 0065, ADR 0071).
- `policy`: the host policies and politeness numbers, as data
  (ADR 0033, ADR 0060, ADR 0061, ADR 0064).
- `events`: the events of the run journal and the type of their sink
  (ADR 0066).
- `limiter` and `retry`: admission against a group's stored time, throttling
  feedback, pauses, the circuit breaker, and which failures are retried
  (ADR 0033, ADR 0064).
- `hostlock`: the per-user lock files that hold each group's stored time
  (ADR 0063).
- `body`: size-capped reading of response bodies and gzip through the pure
  core's decoder (ADR 0032).
- `transport`, `client`, and `download`: the exchange, the polite client,
  and downloads that are streamed, hashed, and resumed after a break
  (ADR 0032, ADR 0033).

Nothing here is public; the package exports nothing.
"""
