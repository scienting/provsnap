# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fault-injection server, its scenarios, and the virtual-time harness.

- `scenarios`: what a scenario scripts, as data, and the one reading of a
  scripted step that the server and the fake transport both follow.
- `server`: the fault server, an HTTP/1.1 server over TLS on loopback with a
  minimal CONNECT proxy, its arrival log, and the throwaway certificates it
  serves. It also builds the environment of a child Python, which keeps the
  network guard, and probes a child for the guard.
- `harness`: the virtual-time rule for a scenario's workers, the policies a
  fault test passes, and the checks that read an arrival log. It also holds
  what several test modules share, so that none imports another: the
  polite client's rig, the check on threads that outlive a test, and the
  network edge's exit scenario.

`scenarios` and `server` use the standard library alone and never import
provsnap or an HTTP library, so the server's log is an independent witness
of what the product sends; the layering guard enforces it.
"""
