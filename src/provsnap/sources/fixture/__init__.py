# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fixture adapter: a built-in source over data that ships with provsnap.

The fixture lets `lock` and `verify` run from end to end with no network,
and shows an adapter's author a complete adapter. Its ID, `fixture`, is
reserved like the IDs of the other built-in adapters, and its records take
their license from the registry that provsnap ships.

**Its origin and data.**
Its one origin is `https://fixtures.provsnap.invalid`, under the top-level
name `.invalid`, which RFC 2606 reserves for names that are sure to be
invalid. No request to it reaches the network: the engine's server answers
it from the files under this package's `data/` directory, through the run's
one client. So the journal, the ceilings, the store, and the retrieval
manifest all see the fixture as they see any source. The adapter itself
opens no file. The data were written for provsnap and are dedicated to the
public domain under `CC0-1.0`; `data/README.md` describes each file.

**Its declarations.**

- Two record sets. `fixture.items`, tier `exact`, inputs `listed`, holds
  the items of the pinned release, from that release's items file, a pinned
  artifact that the release keeps under its own name. `fixture.notes`, tier
  `forward`, inputs `observed`, holds the current notes, from a response
  that the fixture rewrites in place. The tier of each follows from the
  record set alone, whatever the selection ("Record Sets" in the lock
  specification).
- Each `_id` is the record set's name in the singular, a colon, and the
  fixture's ID: `fixture.item:a001` and `fixture.note:a001`. The column
  `fixture_id` holds the ID, and answers the selection's IDs.
- `_public_on` comes from the field `first_public`, an exact date of
  accession: a year, a month, or a day, with that precision, or null, of
  the precision `unknown`. The column `mass` of `fixture.items` is a
  property, in the unit `Da`.
- The selection takes `ids`, `ids_file`, and `record_sets`. An ID is four
  of `a-z` and `0-9`, and both record sets are the default.
- A run may send at most `MAX_REQUESTS` requests to the origin, and its
  file downloads may declare at most `MAX_BYTES` bytes, both of
  `provsnap.sources.fixture.adapter` (ADR 0062).
- The transform is `fixture.normalize`, version 1, with empty `params`, a
  null `seed`, no `tools`, and `recompute: exact`.

**Its responses.**
Every response is checked against a strict schema
(`provsnap.sources.fixture.responses`), so that a member that the schema does
not name, or a required member that is missing, is a typed error with the
upstream origin, exit code 6, and never a null (ADR 0068). A requested ID
that the pinned release lists as removed is missing with the reason
`removed`; one that no record answers is missing with `not_found`.
"""

from provsnap.sources.fixture.adapter import FixtureAdapter

__all__ = ["FixtureAdapter"]
