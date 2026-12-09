# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The toy adapters that the adapter contract suite's own tests run.

- `world`: the toy source's upstream, its bytes by URL, built in memory, and
  the scenarios that the tests give the suite.
- `toys`: `Toy`, an adapter that keeps every rule of the protocol, and one
  adapter for each rule that the suite checks, each breaking that rule alone.
"""
