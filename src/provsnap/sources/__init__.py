# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Source adapters: the base class, the protocol, and the values it exchanges.

This module is the documentation for anyone who writes an adapter, built in
or as a plugin. The protocol and this module are provisional until
provsnap 0.2, and may change before then without a deprecation (ADR 0031).

**What an adapter is.**
An adapter connects provsnap to one source of data. It answers four
questions about the source: which release a recipe means, which requests a
selection needs, how to send them, and how to turn what they return into
records. It does not hash, assign a license, or write the lock: the engine
does each of those. A subclass of `BaseAdapter` declares itself in class
attributes and writes three methods, `resolve`, `plan`, and `normalize`;
the base class gives the fourth, `fetch`.

**The declarations** are class attributes, which the engine and the contract
suite read without running the adapter:

- `id`: the source ID, as "Sources and Pins" in the lock specification
  writes one: `a-z`, then up to 31 of `a-z`, `0-9`, and `_`.
- `hosts`: a tuple of the origins the adapter may reach, each
  `https://<host>` or `https://<host>:<port>` in its canonical form, with
  a lowercase host and no default port, or `()` for a local or non-HTTP
  adapter.
- `normalize_version`: the version of the transform, from 1, raised
  whenever the same input can give a different record ("The Derivation
  Record" in the lock specification).
- `record_sets`: a mapping from each full record-set name, `<id>.<short
  name>`, to its `RecordSetDeclaration`. A declaration holds the Arrow
  schema with `_id`, `_public_on`, and `_public_precision`, each column's
  `ColumnRole`, and the hashed columns. It also holds the `_id` prefix
  ("The `_id`" in the lock specification), the tier, whether the inputs are
  `listed` or `observed`, and the column whose values answer the
  selection's IDs.
- `selection`: a `SelectionRule`, which says which parts of a recipe's
  selection the source takes, the pattern of an ID, and the record sets
  selected by default.
- `ceilings`: the `Ceilings` of a run: the most requests for each declared
  host, and the most bytes that a run's file downloads may declare (ADR
  0062). A flag of `lock` can set either for one run.

**The four methods** each take the `AdapterContext` first:

- `resolve(context, source)` returns a `Resolution`: the releases that the
  source lists, from which the core resolves the recipe's pin, or `None`
  for a source without releases, and a marker of the state it observed.
- `plan(context, source, pin)` returns a `Plan`: the planned requests, each
  a `PlannedRequest`, in the order to send them, and the requested IDs that
  it already knows to be missing, each with a `MissingReason` such as
  `removed`. A requested ID that no record answers and that the plan does
  not name is `not_found`. A plan names each pinned artifact once: two
  artifact names that are equal, or that differ only in ASCII letter case,
  are refused ("Artifacts" in the lock specification). The engine checks
  every plan against the ceilings, and refuses one that requests a URL
  twice, before it sends any planned request.
- `fetch(context, plan)` returns one `Retrieved` for each planned request,
  in plan order. The default sends the requests one at a time, in plan
  order, an `api` request through `context.read_api` and a `file` request
  through `context.download`, and stops at the first failure, which ends
  the run. An adapter that overrides it still reads each body through the
  context, so that each body is stored and listed in the run's retrieval
  manifest.
- `normalize(context, source, retrieved)` is an asynchronous generator of
  pairs of a declared record-set name and an Arrow record batch with the
  declared schema exactly. It is called once for each retrieved artifact
  whose request is marked for normalizing. It reads an API response from
  `retrieved.body` and a file through `context.read_blob`, which hashes the
  blob's bytes on every read (ADR 0072).

The context's transport is bound to the adapter's hosts, and a URL outside
them is refused before it reaches the network.

**Rules.**
An adapter never opens a file, a socket, or a process. It never imports
provsnap's network edge, store, engine, testing helpers, or command line, or
an HTTP library or SQLite, not even for types only: it takes its types from
this module. It builds each `_id` only from identifiers that its source
assigns. A built-in adapter checks every response against a strict schema,
in which a member that the schema does not name, or a required member that is
missing, is a typed error and never a null (ADR 0068). An error message never
holds a value that the source served, because such a value is text that no
rule has accepted. The engine checks each batch that `normalize` yields,
adds the columns that it owns, assigns each record its license, and hashes
it.

**Plugins.**
A package adds an adapter through an entry point of the group
`provsnap.sources`, whose name is the source ID and whose object is the
adapter class. Provsnap imports a plugin only when a recipe names its ID. A
plugin may not claim the ID of a built-in adapter, `fixture`, `huggingface`,
`rcsb`, `pubchem`, or `chembl`, and two plugins may not claim one ID. The lock
records the distribution and the version that supplied each adapter. The
license registry that provsnap ships has no rule for a plugin's record sets,
so a plugin's records are unverified, and a lock that holds them is never
`ok` (ADR 0030).

A plugin is code the user runs, with the user's privileges, and with no
sandbox. The bound transport keeps a well-behaved adapter to its hosts; it
does not contain one that opens its own sockets or files. Install a plugin
only from a source that you trust.

**An example.**
The fixture adapter, `provsnap.sources.fixture`, is a complete adapter over
data that ships with provsnap, and its data's `README.md` describes it.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping

import pyarrow as pa

from provsnap._core.adapters import (
    MISSING_REASONS,
    Ceilings,
    ColumnRole,
    ContentEncoding,
    MissingReason,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.selection import Pin
from provsnap._ports import AdapterContext, Resolution, SourceAdapter

__all__ = [
    "MISSING_REASONS",
    "AdapterContext",
    "BaseAdapter",
    "Ceilings",
    "ColumnRole",
    "ContentEncoding",
    "MissingReason",
    "NormalizedSource",
    "Pin",
    "Plan",
    "PlannedRequest",
    "RecordSetDeclaration",
    "Release",
    "Resolution",
    "ResponseClass",
    "Retrieved",
    "SelectionRule",
    "SourceAdapter",
]


class BaseAdapter(ABC):
    """The base class of a source adapter, with the default `fetch`.

    A subclass gives the six declarations as class attributes and writes
    `resolve`, `plan`, and `normalize`; this module's docstring describes
    each. The declarations are annotated here and assigned by the subclass,
    so a subclass that leaves one out lacks it, and the engine's check of
    the declarations names it.

    Attributes:
        id: The source ID.
        hosts: The origins the adapter may reach.
        normalize_version: The version of the adapter's transform.
        record_sets: Each full record-set name, with its declaration.
        selection: The selection rule, or `None` for a source whose
            normalization the lock specification fixes.
        ceilings: The request ceiling of each host, and the byte ceiling of
            a run.
    """

    id: str
    hosts: tuple[str, ...]
    normalize_version: int
    record_sets: Mapping[str, RecordSetDeclaration]
    selection: SelectionRule | None
    ceilings: Ceilings

    @abstractmethod
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read the releases and the state that the source lists.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized.

        Returns:
            The releases, or `None` for a source without releases, and the
            state marker, or `None`.
        """

    @abstractmethod
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Plan the requests that the selection needs at the pin.

        Args:
            context: The adapter's context, for the reads that planning needs.
            source: The recipe's source, normalized.
            pin: The pin that the core resolved.

        Returns:
            The planned requests, and the requested IDs already known to be
            missing, with their reasons.
        """

    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Send the plan's requests one at a time, in plan order.

        An `api` request goes through `context.read_api` and a `file`
        request through `context.download`, so each body is stored as a
        blob. A failed request raises its error at once, so no later request
        is sent and the run ends.

        Args:
            context: The adapter's context.
            plan: The plan, as `plan` returned it and the engine accepted it.

        Returns:
            One retrieved artifact for each planned request, in plan order,
            each as the context returned it.
        """
        retrieved: list[Retrieved] = []
        for request in plan.requests:
            if request.response_class is ResponseClass.API:
                retrieved.append(await context.read_api(request))
            else:
                retrieved.append(await context.download(request))
        return tuple(retrieved)

    @abstractmethod
    def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Turn one retrieved artifact into record batches.

        Args:
            context: The adapter's context, whose `read_blob` reads a file.
            source: The recipe's source, normalized.
            retrieved: A retrieved artifact whose request is marked for
                normalizing.

        Returns:
            Pairs of a declared full record-set name and a batch of its
            records, with the declared schema exactly.
        """
