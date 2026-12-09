# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `lock` run, which takes a recipe and makes a lock and its snapshot.

`lock_run` composes one run of provsnap's parts, in the order that ADR 0089
holds them:

1. It refuses an output path that names no file, or names a directory, as
   a usage error. It reads the recipe and every file that the recipe names
   through the descriptor walks of `provsnap._engine.inputs`, finds the
   adapter of each source in a worker thread, since finding a plugin
   imports it, and normalizes the recipe. A data error about any of them is
   the user's input, exit 2.
2. It computes each declared host's request ceiling, builds the one
   `HttpTransport` from the settings, so that a certificate or proxy
   setting that cannot be used fails before the store opens, and loads the
   license registry that provsnap ships.
3. It opens the store with `open_run`, and inside it one routing transport,
   which sends the fixture's origin to the in-process fixture server and
   every other origin to the transport. One `PoliteClient` sends through
   it, with the run's journal as its sink and each host's ceiling. Each
   adapter gets a context bound to its own hosts.
4. Each adapter resolves its release, the core resolves the pin, and the
   adapter plans. The core checks the plans together, counting the reads
   that planning already sent, and refuses them before any planned request
   (ADR 0062). Each limit group whose policy has a large-run note, and to
   which the plans send more requests than its threshold, gets its note
   once. The store preflights the bytes that the plans declare.
5. Each adapter fetches, after its context's fetch has begun, so that each
   read is a planning read or not by its phase, and the engine checks that
   `fetch` returned what its context read, one for each planned request,
   in plan order.
6. Each artifact that the plan marks for normalizing is normalized. Every
   batch is checked: a declared and requested record-set name, the
   declared schema exactly, Arrow's full validation, so that no string that
   is not UTF-8 reaches a table, and each `_id` by its grammar and its
   declared prefix. Then the engine adds `_source`, `_release`, and
   `_artifact`, tags each record's license, hashes each record, and hands
   the rows to the table store; once a table is stored, its record set's
   row joins the catalog.
7. The core accounts the requested IDs and assembles the lock, which it
   reads back through the strict lock reader. Once the client has closed,
   the store's snapshot writer places the retrieval manifest, the lock, and
   the journal's link (ADR 0082). After the store closes, the lock's bytes
   go to the user's output file through a temporary file in its directory
   and a rename, so that a failure leaves the old file whole, and a run
   that fails writes none. A lock that cannot be written there is a usage
   error that names the path and the reason, whatever the reason is.

Who is at fault decides each failure's exit (ADR 0070). A break of the
adapter protocol is the adapter's defect: `plugin.invalid`, exit 2, for a
plugin, and an `InternalError`, exit 1, for a built-in adapter. So is a
method of the wrong kind, found where the engine calls it: a `resolve`,
`plan`, or `fetch` whose result cannot be awaited, or a `normalize` that
returns no async iterator. A value from a response that breaks a rule of
the lock specification is an upstream data error, exit 6, and its message
names the rule's code and the record set, never the value.
"""

import errno
import inspect
import os
import platform as platform_module
import random
import sys
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
)
from contextlib import AsyncExitStack, aclosing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import Final, Protocol

import pyarrow as pa
from anyio import to_thread
from pydantic import ValidationError

from provsnap._clock import SystemClock
from provsnap._core.adapters import (
    AdapterDeclarations,
    Plan,
    RecordSetDeclaration,
    ResponseClass,
    Retrieved,
    with_record_sets,
)
from provsnap._core.assembly import (
    AssembledLock,
    PinnedInput,
    RecordSetResult,
    SourceResult,
    StoredTable,
    assemble_lock,
)
from provsnap._core.assembly import RunContext as LockRunContext
from provsnap._core.canonical import JsonValue
from provsnap._core.errors import (
    DataError,
    InputFileRefusedError,
    InternalError,
    Origin,
    UsageError,
)
from provsnap._core.lock import Environment, Program
from provsnap._core.lock import Retrieval as SourceRetrieval
from provsnap._core.manifest import ManifestKind, ManifestRow, manifest_bytes
from provsnap._core.planning import (
    SourcePlan,
    account_requested,
    adapter_defect,
    check_plans,
    run_ceilings,
)
from provsnap._core.recipe import (
    Listed,
    NormalizedRecipe,
    NormalizedSource,
    Recipe,
    RecipeHeading,
    annotation_labels,
    normalize_recipe,
    resolve_pin,
)
from provsnap._core.records import check_record_id, record_sha256
from provsnap._core.selection import Pin
from provsnap._engine.context import Retrieval, RunContext
from provsnap._engine.discovery import (
    BUILT_IN_ADAPTERS,
    BuiltIn,
    FoundAdapter,
    discover,
)
from provsnap._engine.fixture_server import FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.inputs import read_recipe, read_tree_file, user_input
from provsnap._engine.routing import RoutingTransport
from provsnap._engine.settings import Settings, read_settings
from provsnap._engine.tagging import LicenseTagger
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._net.client import PoliteClient
from provsnap._net.hostlock import HostLockFiles, lock_directory
from provsnap._net.limiter import Politeness, StoredTime
from provsnap._net.policy import POLICIES, PolicyTable
from provsnap._net.urls import UrlOrigin, origin_from_text, parse_url
from provsnap._ports import Clock, Resolution, TableWriter, Transport
from provsnap._store.catalog import SqliteBuild
from provsnap._store.disk import Access
from provsnap._store.layout import manifest_name
from provsnap._store.store import RunOptions, RunStore, open_run
from provsnap._store.tables import RESERVED_FIELDS, SORT_LIMIT, ParquetTableStore

__all__ = [
    "DEFAULT_OUTPUT",
    "HealedBlob",
    "LockResult",
    "RebuiltSnapshot",
    "RunParts",
    "lock_run",
    "rebuild_from_sources",
    "run_lock",
    "system_parts",
]

DEFAULT_OUTPUT: Final = "snapshot.lock"
"""The output file of `lock` when none is named, in the working directory."""

PROGRAM: Final = "provsnap"
"""The program's name, as a lock's `context.tool` records it."""

_PACKAGE: Final = Path(__file__).resolve().parent.parent
"""The directory of the installed `provsnap` package."""

FIXTURE_DATA: Final = _PACKAGE / "sources" / "fixture" / "data"
"""The data that the fixture server serves in a run: the package's own."""

_LICENSES: Final = _PACKAGE / "licenses"
_REGISTRY: Final = "registry.toml"

_FIELDS: Final = {reserved.name: reserved for reserved in RESERVED_FIELDS}
_ID: Final = "_id"

# Each system's and each machine's name in a platform's name, such as
# `linux-64`, as conda-forge names its platforms.
_SYSTEMS: Final = {"linux": "linux", "darwin": "osx", "win32": "win"}
_WIDE: Final = frozenset({"x86_64", "amd64"})
_ARM: Final = frozenset({"aarch64", "arm64"})

_TIMESTAMP: Final = "%Y-%m-%dT%H:%M:%SZ"
_BITS: Final = 64
_NO_FILE: Final = "the path names no file"

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""


class RunRandom(Protocol):
    """A source of random draws for the store's names and the client's jitter.

    `random.SystemRandom` is one in the process, and a test passes one with
    a fixed seed.
    """

    def getrandbits(self, k: int, /) -> int:
        """Return a whole number of `k` random bits.

        Args:
            k: The number of bits.

        Returns:
            A number from 0 to `2**k - 1`.
        """
        ...

    def random(self) -> float:
        """Draw a number.

        Returns:
            A number from 0 to 1.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class RunParts:
    """The parts of a run that come from the process, which a test replaces.

    Attributes:
        clock: The run's clock.
        stored: Each limit group's stored time: the host-lock files in the
            process.
        politeness: The politeness state that every client of the process
            shares.
        source: The random draws of the run.
        policies: The policy of each origin's limit group.
        built_ins: The built-in adapters, by source ID.
        local: The transport of each origin that is served in the process:
            the fixture server, by default over the package's data.
        platform: The platform, as `sys.platform` names it.
        home: The user's home directory.
        access: Who runs provsnap, and whether the store is declared shared.
    """

    clock: Clock
    stored: StoredTime
    politeness: Politeness
    source: RunRandom
    policies: PolicyTable = POLICIES
    built_ins: Mapping[str, BuiltIn] = BUILT_IN_ADAPTERS
    local: Mapping[UrlOrigin, Transport] = field(
        default_factory=lambda: {FIXTURE_ORIGIN: FixtureServer(FIXTURE_DATA)}
    )
    platform: str
    home: Path
    access: Access


@dataclass(frozen=True, slots=True, kw_only=True)
class HealedBlob:
    """A blob that a run's download replaced, because the stored one failed its check.

    Attributes:
        url: The URL it was downloaded from, in redacted form.
        raw_sha256: The digest of its bytes as served.
    """

    url: str
    raw_sha256: str


@dataclass(frozen=True, slots=True, kw_only=True)
class LockResult:
    """What a `lock` run made.

    Attributes:
        snapshot_id: The lock's snapshot ID.
        output: The file that the lock was written to.
        verdict: The license verdict over every record of the lock.
        reason_codes: The verdict's reason codes, sorted.
        healed: Each blob that the run healed (ADR 0072).
        notices: Each notice that the run handed on, in order: the store
            lock's waiting notice and the large-run notes.
    """

    snapshot_id: str
    output: Path
    verdict: str
    reason_codes: tuple[str, ...]
    healed: tuple[HealedBlob, ...]
    notices: tuple[str, ...]


# One process-wide politeness state, which every run of the process shares,
# so that two runs in two threads keep one rate for each limit group.
_POLITENESS: Final = Politeness()


def system_parts(environ: Mapping[str, str], settings: Settings) -> RunParts:
    """Give the parts of a run in this process.

    Args:
        environ: The environment, from which the home directory and the
            host-lock directory are read; with no `HOME`, the home is the
            user database's, never the process's.
        settings: The run's settings.

    Returns:
        The system's clock, the host-lock files, the process's politeness
        state, `random.SystemRandom`, the shipped policies and built-in
        adapters, the fixture server over the package's data, and the
        effective user.

    Raises:
        UsageError: If the environment has no `HOME`, and the user database
            has no home directory for the effective user.
    """
    home = resolve_home_if_needed(
        environ,
        platform=sys.platform,
        need_host_locks=True,
        host_locks_override=settings.host_locks,
    )
    directory = lock_directory(environ, sys.platform, home, settings.host_locks)
    return RunParts(
        clock=SystemClock(),
        stored=HostLockFiles(directory),
        politeness=_POLITENESS,
        source=random.SystemRandom(),
        platform=sys.platform,
        home=home,
        access=Access(user=os.geteuid(), shared=settings.store_shared),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class RebuiltSnapshot:
    """What an upstream `sync` rebuild produced and admitted into the store.

    Attributes:
        assembled: The assembled rebuilt lock checked against the target lock.
        store: The store's root path.
        admitted_blobs: Number of retrieved blobs recorded in this rebuild.
        admitted_tables: Number of record-set tables stored and verified.
        notices: Each notice handed on during the rebuild.
    """

    assembled: AssembledLock
    store: Path
    admitted_blobs: int
    admitted_tables: int
    notices: tuple[str, ...]


async def rebuild_from_sources(  # noqa: PLR0913 - mirrors `run_lock` for upstream sync
    normalized: NormalizedRecipe,
    *,
    environ: Mapping[str, str],
    settings: Settings,
    parts: RunParts,
    before_admit: Callable[[AssembledLock], None],
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
    run_options: RunOptions | None = None,
    sort_limit: int = SORT_LIMIT,
    notice: Notice | None = None,
) -> RebuiltSnapshot:
    """Re-fetch and normalize a lock's sources from upstream, verifying before admit.

    Unlike `run_lock`, this never reads a recipe file and never writes a lockfile
    to the working tree. `before_admit` is called with the assembled rebuilt
    lock before `store.write_snapshot` runs; if it raises (for example
    `IntegrityError` on an `exact`-tier mismatch or `DriftDetectedError` on a
    drifted `forward` record set), nothing is registered under the snapshot ID.

    Args:
        normalized: The `NormalizedRecipe` reconstructed from `lock.content.sources`.
        environ: Process environment supplying TLS, proxy, and store settings.
        settings: Parsed settings from `environ`.
        parts: Process-level parts (clock, politeness, local transports, access).
        before_admit: Callback verifying the rebuilt lock against the target lock.
        max_requests: Optional per-host request ceiling overrides.
        max_bytes: Optional byte ceiling override.
        run_options: Optional store open overrides for tests.
        sort_limit: In-memory sort limit for Parquet table writing.
        notice: Optional callback receiving runtime notices.

    Returns:
        The `RebuiltSnapshot` describing the admitted tables and blobs.
    """
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    source_ids = [source.id for source in normalized.sources]
    with user_input():
        found = await to_thread.run_sync(
            lambda: discover(source_ids, built_ins=parts.built_ins)
        )
    declared = {source_id: adapter.declarations for source_id, adapter in found.items()}
    tagger = LicenseTagger(await _registry())
    ceilings = run_ceilings(declared.values(), max_requests=max_requests)
    check_plans((), max_bytes=max_bytes)
    origins = {
        source_id: _origins(adapter.declarations)
        for source_id, adapter in found.items()
    }
    every = frozenset().union(*origins.values())
    local = {
        origin: served for origin, served in parts.local.items() if origin in every
    }
    from provsnap._net.transport import (  # noqa: PLC0415 - deferred so offline commands do not import httpx2
        HttpTransport,
    )

    transport = HttpTransport(
        every - set(local),
        environ=environ,
        policies=parts.policies,
        contact=settings.contact,
        ca_bundle=settings.ca_bundle,
    )
    async with open_run(
        environ,
        platform=parts.platform,
        home=parts.home,
        access=parts.access,
        clock=parts.clock,
        source=parts.source,
        notice=hand_on,
        options=run_options,
    ) as store:
        tables = ParquetTableStore(store.files, sort_limit=sort_limit)
        client = PoliteClient(
            RoutingTransport(transport, local=local, origins=every),
            origins=every,
            policies=parts.policies,
            politeness=parts.politeness,
            stored=parts.stored,
            clock=parts.clock,
            source=parts.source,
            sink=store.journal.sink,
            info=transport.info,
            ceilings={_origin(host): ceiling for host, ceiling in ceilings.items()},
        )
        async with transport, client:
            contexts = {
                source_id: _build_context(
                    source_id,
                    declarations=found[source_id].declarations,
                    parts=parts,
                    max_bytes=max_bytes,
                    store=store,
                    client=client,
                )
                for source_id in source_ids
            }
            run = _Run(
                normalized=normalized,
                found=found,
                origins=origins,
                parts=parts,
                tagger=tagger,
                max_requests=max_requests,
                max_bytes=max_bytes,
                hand_on=hand_on,
            )
            done = await run.work(store, client, tables, ceilings, contexts=contexts)
            retrieved_count = sum(len(ctx.retrievals) for ctx in contexts.values())
        assembled = await _assembled(run, done, store)
        before_admit(assembled)
        await store.write_snapshot(assembled.data, manifest=done.manifest or None)
        store_location = store.location
    return RebuiltSnapshot(
        assembled=assembled,
        store=store_location,
        admitted_blobs=retrieved_count,
        admitted_tables=len(assembled.lock.content.record_sets),
        notices=tuple(notices),
    )


async def lock_run(  # noqa: PLR0913 - the run's options, each a keyword after the recipe
    recipe: Path,
    *,
    environ: Mapping[str, str],
    output: Path | None = None,
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
    run_options: RunOptions | None = None,
    sort_limit: int = SORT_LIMIT,
    notice: Notice | None = None,
) -> LockResult:
    """Lock a recipe: the coroutine of `provsnap lock` and of both public forms.

    Args:
        recipe: The recipe's path, as the user gave it.
        environ: The environment, from which the settings and the store's
            location are read.
        output: The file to write the lock to; `snapshot.lock` in the
            working directory when `None`.
        max_requests: The request ceiling that the run sets for a host, by
            the host as its adapter declares it; `None` for none.
        max_bytes: The byte ceiling that the run sets for every adapter's
            plan; `None` to keep each adapter's own.
        run_options: How the store is opened, or `None` for the defaults.
        sort_limit: The most bytes of rows that a table's writing sorts in
            memory before it writes sorted runs.
        notice: What each notice is handed to as it happens, besides the
            result's list; `None` for nothing.

    Returns:
        The snapshot ID, the output file, the verdict, the healed blobs, and
        the notices.

    Raises:
        ProvsnapError: The run's failure, as `run_lock` raises it.
        BaseExceptionGroup: What the run and the store's journal raised
            together, which a caller turns into one error.
    """
    settings = read_settings(environ)
    return await run_lock(
        recipe,
        environ=environ,
        settings=settings,
        parts=system_parts(environ, settings),
        output=output,
        max_requests=max_requests,
        max_bytes=max_bytes,
        run_options=run_options,
        sort_limit=sort_limit,
        notice=notice,
    )


async def run_lock(  # noqa: PLR0913 - the run's parts and options, each a keyword after the recipe
    recipe: Path,
    *,
    environ: Mapping[str, str],
    settings: Settings,
    parts: RunParts,
    output: Path | None = None,
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
    run_options: RunOptions | None = None,
    sort_limit: int = SORT_LIMIT,
    notice: Notice | None = None,
) -> LockResult:
    """Lock a recipe with the parts given.

    Args:
        recipe: The recipe's path, as the user gave it.
        environ: The environment, from which the transport's certificate and
            proxy settings and the store's location are read.
        settings: The run's settings, read from `environ`.
        parts: The parts of the run that come from the process.
        output: The file to write the lock to; `snapshot.lock` in the
            working directory when `None`.
        max_requests: The request ceiling that the run sets for a host;
            `None` for none.
        max_bytes: The byte ceiling that the run sets for every plan; `None`
            for each adapter's own.
        run_options: How the store is opened, or `None` for the defaults.
        sort_limit: The in-memory sort size of each table's writing, in
            bytes.
        notice: What each notice is handed to as it happens; `None` for
            nothing.

    Returns:
        What the run made.

    Raises:
        InputFileRefusedError: If the recipe or a file it names is refused.
        UsageError: If a ceiling that the run sets cannot be used, the
            output path names no file or names a directory, which is
            refused before the run, or the lock cannot be written there.
        ProvsnapError: Each failure of a step, with the exit of its family.
        BaseExceptionGroup: What the run and the store's journal raised
            together.
    """
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    path = Path(DEFAULT_OUTPUT) if output is None else output
    await to_thread.run_sync(lambda: _check_output(path))
    recipe_input = await read_recipe(recipe)
    source_ids = sorted({source.id for source in recipe_input.recipe.source})
    with user_input():
        found = await to_thread.run_sync(
            lambda: discover(source_ids, built_ins=parts.built_ins)
        )
    declared = {source_id: adapter.declarations for source_id, adapter in found.items()}
    tagger = LicenseTagger(await _registry())
    labels = annotation_labels(tagger.registry, tagger.reference)
    needs_listed = _needs_listed_sources(recipe_input.recipe)
    normalized: NormalizedRecipe | None = None
    if not needs_listed:
        with user_input():
            normalized = await to_thread.run_sync(
                lambda: normalize_recipe(
                    recipe_input.recipe,
                    recipe_input.files,
                    labels=labels,
                    declared=declared,
                )
            )
    ceilings = run_ceilings(declared.values(), max_requests=max_requests)
    # The byte ceiling is checked where the plans are, before any context
    # takes it as the cap of a file of unknown size.
    check_plans((), max_bytes=max_bytes)
    origins = {
        source_id: _origins(adapter.declarations)
        for source_id, adapter in found.items()
    }
    every = frozenset().union(*origins.values())
    local = {
        origin: served for origin, served in parts.local.items() if origin in every
    }
    from provsnap._net.transport import (  # noqa: PLC0415 - deferred so offline commands do not import httpx2
        HttpTransport,
    )

    transport = HttpTransport(
        every - set(local),
        environ=environ,
        policies=parts.policies,
        contact=settings.contact,
        ca_bundle=settings.ca_bundle,
    )
    async with open_run(
        environ,
        platform=parts.platform,
        home=parts.home,
        access=parts.access,
        clock=parts.clock,
        source=parts.source,
        notice=hand_on,
        options=run_options,
    ) as store:
        tables = ParquetTableStore(store.files, sort_limit=sort_limit)
        client = PoliteClient(
            RoutingTransport(transport, local=local, origins=every),
            origins=every,
            policies=parts.policies,
            politeness=parts.politeness,
            stored=parts.stored,
            clock=parts.clock,
            source=parts.source,
            sink=store.journal.sink,
            info=transport.info,
            ceilings={_origin(host): ceiling for host, ceiling in ceilings.items()},
        )
        async with transport, client:
            contexts = {
                source_id: _build_context(
                    source_id,
                    declarations=found[source_id].declarations,
                    parts=parts,
                    max_bytes=max_bytes,
                    store=store,
                    client=client,
                )
                for source_id in source_ids
            }
            if normalized is None:
                listed = await _load_listed(found, contexts)
                with user_input():
                    normalized = await to_thread.run_sync(
                        lambda: normalize_recipe(
                            recipe_input.recipe,
                            recipe_input.files,
                            labels=labels,
                            listed=listed,
                            declared=declared,
                        )
                    )
            run = _Run(
                normalized=normalized,
                found=found,
                origins=origins,
                parts=parts,
                tagger=tagger,
                max_requests=max_requests,
                max_bytes=max_bytes,
                hand_on=hand_on,
            )
            done = await run.work(store, client, tables, ceilings, contexts=contexts)
        assembled = await _assembled(run, done, store)
        written = await store.write_snapshot(
            assembled.data, manifest=done.manifest or None
        )
    await _write_output(path, assembled.data, parts.source)
    verdict = assembled.lock.licensing.verdict
    return LockResult(
        snapshot_id=written.snapshot_id,
        output=path,
        verdict=verdict.verdict.value,
        reason_codes=tuple(code.value for code in verdict.reason_codes),
        healed=done.healed,
        notices=tuple(notices),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _Done:
    """What the run's work inside the client made."""

    results: tuple[SourceResult, ...]
    manifest: bytes
    healed: tuple[HealedBlob, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Planned:
    """One source's adapter, context, resolution, pin, and checked plan."""

    source: NormalizedSource
    adapter: FoundAdapter
    context: RunContext
    resolution: Resolution
    pin: dict[str, JsonValue]
    plan: SourcePlan
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class _Run:
    """What the run's work needs from before the store opens."""

    normalized: NormalizedRecipe
    found: Mapping[str, FoundAdapter]
    origins: Mapping[str, frozenset[UrlOrigin]]
    parts: RunParts
    tagger: LicenseTagger
    max_requests: Mapping[str, int] | None
    max_bytes: int | None
    hand_on: Callable[[str], None]

    async def work(
        self,
        store: RunStore,
        client: PoliteClient,
        tables: ParquetTableStore,
        ceilings: Mapping[str, int],
        *,
        contexts: Mapping[str, RunContext] | None = None,
    ) -> _Done:
        """Plan, fetch, and normalize every source, inside the open client.

        Args:
            store: The run's open store.
            client: The run's open client.
            tables: The table store over the store's files.
            ceilings: The request ceiling of each declared host.
            contexts: Optional existing run contexts keyed by source ID.

        Returns:
            Each source's result, the retrieval manifest, and the healed blobs.
        """
        active_contexts = (
            dict(contexts)
            if contexts is not None
            else {
                source.id: self._context(source.id, store, client)
                for source in self.normalized.sources
            }
        )
        planned = [
            await self._plan(source, active_contexts[source.id])
            for source in self.normalized.sources
        ]
        sent = {host: client.counted(_origin(host)) for host in ceilings}
        check_plans(
            [one.plan for one in planned],
            max_requests=self.max_requests,
            max_bytes=self.max_bytes,
            sent=sent,
        )
        self._large_run_notes(planned)
        await store.blobs.preflight(_declared_bytes(one.plan.plan for one in planned))
        fetched: list[tuple[_Planned, tuple[Retrieved, ...], datetime]] = []
        for one in planned:
            retrieved = await _fetch(one)
            fetched.append((one, retrieved, self.parts.clock.wall()))
        results = [
            await self._normalize(one, retrieved, finished, store, tables)
            for one, retrieved, finished in fetched
        ]
        retrievals = [
            read for context in active_contexts.values() for read in context.retrievals
        ]
        return _Done(
            results=tuple(results),
            manifest=manifest_bytes(_manifest_row(read) for read in retrievals),
            healed=tuple(
                HealedBlob(url=read.url, raw_sha256=read.raw_sha256)
                for read in retrievals
                if read.healed
            ),
        )

    def _context(
        self, source_id: str, store: RunStore, client: PoliteClient
    ) -> RunContext:
        declarations = self.found[source_id].declarations
        ceiling = self.max_bytes
        return RunContext(
            source=source_id,
            hosts=declarations.hosts,
            client=client,
            policies=self.parts.policies,
            blobs=store.blobs,
            clock=self.parts.clock,
            max_bytes=declarations.ceilings.max_bytes if ceiling is None else ceiling,
        )

    async def _plan(self, source: NormalizedSource, context: RunContext) -> _Planned:
        found = self.found[source.id]
        started_at = self.parts.clock.wall()
        with found.checking():
            resolution = await _awaited(
                found.adapter.resolve(context, source), "resolve", source.id
            )
        if type(resolution) is not Resolution:
            msg = (
                f"the adapter of {source.id} resolves to something other than a"
                " Resolution"
            )
            raise adapter_defect(msg, source.id)
        with user_input():
            pin = resolve_pin(source.as_of, source.release, resolution.releases)
        with found.checking():
            plan = await _awaited(
                found.adapter.plan(context, source, _pin(pin)), "plan", source.id
            )
        if type(plan) is not Plan:
            msg = f"the adapter of {source.id} plans something other than a Plan"
            raise adapter_defect(msg, source.id)
        allowed = self.origins[source.id]
        planned = SourcePlan(
            source=source,
            declarations=found.declarations,
            plan=plan,
            origins=tuple(context.origin_of(request) for request in plan.requests),
            urls=tuple(
                parse_url(request.url, allowed).text for request in plan.requests
            ),
        )
        return _Planned(
            source=source,
            adapter=found,
            context=context,
            resolution=resolution,
            pin=pin,
            plan=planned,
            started_at=started_at,
        )

    def _large_run_notes(self, planned: Iterable[_Planned]) -> None:
        # Each limit group's planned requests; a group whose policy has a
        # note, and whose count passes its threshold, gets the note once.
        counts: dict[str, int] = {}
        for one in planned:
            for origin in one.plan.origins:
                policy = self.parts.policies.group_for(_origin(origin))
                counts[policy.name] = counts.get(policy.name, 0) + 1
        noted: set[str] = set()
        for one in planned:
            for origin in one.plan.origins:
                policy = self.parts.policies.group_for(_origin(origin))
                note = policy.large_run_note
                if (
                    note is not None
                    and policy.name not in noted
                    and counts[policy.name] > policy.numbers.large_run_threshold
                ):
                    noted.add(policy.name)
                    self.hand_on(note)

    async def _normalize(
        self,
        one: _Planned,
        retrieved: tuple[Retrieved, ...],
        finished_at: datetime,
        store: RunStore,
        tables: ParquetTableStore,
    ) -> SourceResult:
        source, found = one.source, one.adapter
        declarations = _effective_declarations(found, source)
        names = sorted(f"{source.id}.{short}" for short in source.record_sets)
        release = one.pin.get("release")
        answers = _Answers()
        stored: dict[str, StoredTable] = {}
        async with AsyncExitStack() as stack:
            writers = {
                name: await stack.enter_async_context(
                    tables.open_table(name, _declared(declarations, name).description)
                )
                for name in names
            }
            for item in retrieved:
                request = item.request
                if request is None or not request.normalized:
                    continue
                batches = _Batches(
                    source=source.id,
                    declarations=declarations,
                    requested=frozenset(names),
                    release=release if isinstance(release, str) else None,
                    artifact=item.raw_sha256,
                    tagger=self.tagger,
                    answers=answers,
                )
                pairs = _pairs(
                    found.adapter.normalize(one.context, source, item), source.id
                )
                with found.checking():
                    await _feed(batches, pairs, writers)
            for name in names:
                record = await _from_upstream(writers[name].finish())
                await store.catalog.add_record_set(record)
                stored[name] = StoredTable(
                    records=record.records,
                    schema_sha256=record.schema_sha256,
                    root_sha256=record.root_sha256,
                    license_root_sha256=record.license_root_sha256,
                    licenses=self.tagger.counts(name),
                )

        def _pinned_for(rs_name: str) -> tuple[PinnedInput, ...]:
            return tuple(
                PinnedInput(
                    name=item.request.artifact, content_sha256=item.content_sha256
                )
                for item in retrieved
                if item.request is not None
                and item.request.normalized
                and item.request.artifact is not None
                and (
                    item.request.record_sets is None
                    or rs_name in item.request.record_sets
                )
            )

        accession = any(
            decl.roles["_public_on"].accession is True
            for decl in declarations.record_sets.values()
        )
        excluded = one.plan.plan.excluded
        if excluded is None and source.window is not None:
            post_excluded = getattr(found.adapter, "window_excluded", None)
            if post_excluded is not None:
                excluded = post_excluded
        select = account_requested(
            source,
            one.plan.plan.missing,
            answers.values(),
            pin=_pin(one.pin),
            excluded=excluded,
            accession=accession,
            parts=one.plan.plan.parts,
        )
        return SourceResult(
            source=source,
            declarations=declarations,
            adapter=found.provenance,
            retrieval=SourceRetrieval(
                source=source.id,
                started_at=_timestamp(one.started_at),
                finished_at=_timestamp(finished_at),
                upstream_state=one.resolution.upstream_state,
            ),
            pin=one.pin,
            select=select,
            record_sets=tuple(
                RecordSetResult(
                    name=name,
                    table=stored[name],
                    inputs=_pinned_for(name)
                    if _declared(declarations, name).inputs == "listed"
                    else (),
                )
                for name in names
            ),
        )


class _Answers:
    """The values of the `selected_by` columns of a source's records.

    Strings and nulls are kept once each, and of any other value only the
    first, which is enough for the accounting to refuse it.
    """

    def __init__(self) -> None:
        self._seen: set[str | None] = set()
        self._other: list[object] = []

    def add(self, values: Iterable[object]) -> None:
        for value in values:
            if value is None or type(value) is str:
                self._seen.add(value)
            elif not self._other:
                self._other.append(value)

    def values(self) -> list[object]:
        return [*self._seen, *self._other]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Batches:
    """What checks and completes each batch that one artifact's `normalize` yields."""

    source: str
    declarations: AdapterDeclarations
    requested: frozenset[str]
    release: str | None
    artifact: str
    tagger: LicenseTagger
    answers: _Answers

    def prepared(self, name: str, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Check a batch, and add the reserved columns that the engine writes.

        Runs in a worker thread.

        Args:
            name: The record-set name that the adapter yielded.
            batch: The batch that it yielded with it.

        Returns:
            The batch with `_source`, `_release`, `_artifact`, `_license`,
            `_license_rule`, and `_record_sha256` added.

        Raises:
            PluginInvalidError: If a plugin yields a name that it does not
                declare or the selection does not request, a batch that does
                not have the declared schema or fails Arrow's full
                validation, or an `_id` without its declared prefix.
            InternalError: For the same in a built-in adapter.
            DataError: If a value breaks a rule of the lock specification,
                with the upstream origin.
        """
        declaration = self.declarations.record_sets.get(name)
        if declaration is None or name not in self.requested:
            msg = (
                f"the adapter of {self.source} yields a batch of a record set that"
                " it does not declare or the selection does not request"
            )
            raise adapter_defect(msg, self.source)
        if not batch.schema.equals(declaration.schema):
            msg = (
                f"the adapter of {self.source} yields a batch of {name} that does not"
                " have the declared schema"
            )
            raise adapter_defect(msg, self.source)
        try:
            batch.validate(full=True)
        except pa.ArrowException:
            msg = (
                f"the adapter of {self.source} yields a batch of {name} that fails"
                " Arrow's full validation, as a string that is not UTF-8 does"
            )
            raise adapter_defect(msg, self.source) from None
        rows = batch.to_pylist()
        prefix = f"{declaration.id_prefix}:"
        for row in rows:
            record_id = self._checked(name, lambda row=row: check_record_id(row[_ID]))
            if not record_id.startswith(prefix):
                msg = (
                    f"the adapter of {self.source} yields a record of {name} whose"
                    " _id lacks the declared prefix"
                )
                raise adapter_defect(msg, self.source)
        hashes = [
            self._checked(
                name, lambda row=row: record_sha256(declaration.description, row)
            )
            for row in rows
        ]
        if declaration.selected_by is not None:
            self.answers.add(row[declaration.selected_by] for row in rows)
        count = batch.num_rows
        tagged = self.tagger.tag(name, batch)
        for column, value in (
            ("_source", self.source),
            ("_release", self.release),
            ("_artifact", self.artifact),
        ):
            reserved = _FIELDS[column]
            tagged = tagged.append_column(
                reserved, pa.array([value] * count, type=reserved.type)
            )
        reserved = _FIELDS["_record_sha256"]
        return tagged.append_column(reserved, pa.array(hashes, type=reserved.type))

    def _checked[T](self, name: str, check: Callable[[], T]) -> T:
        # A value from a response that breaks a rule: an upstream data error,
        # whose message names the rule's code and never the value.
        try:
            return check()
        except DataError as error:
            msg = (
                f"a record that the adapter of {self.source} yields for {name} breaks"
                f" a rule of the lock specification: {error.code}"
            )
            refused = type(error)(msg)
        raise refused.attach_origin(Origin.UPSTREAM)


async def _awaited[T](result: Awaitable[T], method: str, source_id: str) -> T:
    # What one of the adapter's coroutine methods returned, awaited; a method
    # of another kind, such as a plain function, breaks the protocol.
    if not inspect.isawaitable(result):
        msg = (
            f"the adapter of {source_id} has a {method} that returns something that"
            " cannot be awaited"
        )
        raise adapter_defect(msg, source_id)
    return await result


async def _pairs(
    pairs: object, source_id: str
) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
    # The adapter's pairs, each checked as a name and a record batch; the
    # adapter's iterator is closed however the iteration ends. A `normalize`
    # that returns no async iterator, such as a coroutine function, breaks
    # the protocol; a coroutine that it returned is closed, never awaited.
    if not isinstance(pairs, AsyncIterator):
        if inspect.iscoroutine(pairs):
            pairs.close()
        msg = (
            f"the adapter of {source_id} has a normalize that returns something other"
            " than an async iterator"
        )
        raise adapter_defect(msg, source_id)
    try:
        async for pair in pairs:
            if (
                type(pair) is not tuple
                or len(pair) != 2  # noqa: PLR2004 - a pair
                or type(pair[0]) is not str
                or not isinstance(pair[1], pa.RecordBatch)
            ):
                msg = (
                    f"the adapter of {source_id} yields something other than a pair of"
                    " a record-set name and a record batch"
                )
                raise adapter_defect(msg, source_id)
            yield pair
    finally:
        close = getattr(pairs, "aclose", None)
        if close is not None:
            await close()


async def _feed(
    batches: "_Batches",
    pairs: AsyncGenerator[tuple[str, pa.RecordBatch]],
    writers: Mapping[str, TableWriter],
) -> None:
    # Each pair that one artifact's `normalize` yields, checked and completed
    # in a worker thread, then handed to its table's writer.
    async with aclosing(pairs) as checked:
        async for name, batch in checked:
            prepared = await to_thread.run_sync(partial(batches.prepared, name, batch))
            await _from_upstream(writers[name].add(prepared))


async def _fetch(one: _Planned) -> tuple[Retrieved, ...]:
    # The adapter's fetch, once its context's fetch has begun, checked as
    # one artifact that the context read for each planned request, in order.
    context, found = one.context, one.adapter
    requests = one.plan.plan.requests
    context.begin_fetch()
    with found.checking():
        retrieved = await _awaited(
            found.adapter.fetch(context, one.plan.plan), "fetch", one.source.id
        )
    if (
        type(retrieved) is not tuple
        or len(retrieved) != len(requests)
        or not all(
            type(item) is Retrieved and context.issued(item) and item.request == request
            for item, request in zip(retrieved, requests, strict=False)
        )
    ):
        msg = (
            f"the fetch of {one.source.id} does not return one artifact that its"
            " context read for each planned request, in plan order"
        )
        raise adapter_defect(msg, one.source.id)
    return retrieved


async def _from_upstream[T](work: Awaitable[T]) -> T:
    # A data error of the table store's rows carries no origin; the rows came
    # from responses.
    try:
        return await work
    except DataError as error:
        if error.origin is None:
            error.attach_origin(Origin.UPSTREAM)
        raise


async def _assembled(run: _Run, done: _Done, store: RunStore) -> AssembledLock:
    context = LockRunContext(
        created_at=_timestamp(run.parts.clock.wall()),
        tool=Program(name=PROGRAM, version=version(PROGRAM)),
        environment=_environment(),
        manifest_name=manifest_name(store.run_id),
        manifest=done.manifest,
    )
    tagger = run.tagger
    return await to_thread.run_sync(
        lambda: assemble_lock(
            run.normalized,
            done.results,
            registry=tagger.registry,
            reference=tagger.reference,
            run=context,
        )
    )


async def _registry() -> bytes:
    # The registry that provsnap ships; one that cannot be read is a defect
    # in what provsnap ships.
    try:
        data = await read_tree_file(_LICENSES, _REGISTRY)
    except InputFileRefusedError as error:
        raise InternalError(str(error)) from error
    if data is None:
        msg = "the license registry that provsnap ships is missing"
        raise InternalError(msg)
    return data


async def _write_output(path: Path, data: bytes, source: RunRandom) -> None:
    token = f"{source.getrandbits(_BITS):016x}"
    await to_thread.run_sync(lambda: _replace(path, data, token))


def _check_output(path: Path) -> None:
    # Runs in a worker thread. A path that names no file, or names a
    # directory, is refused before the run fetches anything; any other
    # reason that the lock cannot be written is found as it is written.
    if path.name in {"", ".."}:
        raise _unwritable(path, _NO_FILE)
    try:
        directory = path.is_dir()
    except (OSError, ValueError):
        return
    if directory:
        raise _unwritable(path, os.strerror(errno.EISDIR))


def _replace(path: Path, data: bytes, token: str) -> None:
    # Runs in a worker thread. The bytes go to a new file beside the output,
    # which a rename then puts in its place.
    try:
        temporary = path.with_name(f".{path.name}.{token}.tmp")
        handle = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o666,
        )
    except OSError as error:
        raise _unwritable(path, _reason(error)) from None
    except ValueError:
        # An empty name, a null byte, or a character that cannot be encoded,
        # which Python refuses before any system call.
        raise _unwritable(path, _NO_FILE) from None
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(handle, view) :]
            os.fsync(handle)
        finally:
            os.close(handle)
        temporary.replace(path)
    except OSError as error:
        with suppress(OSError):
            temporary.unlink()
        raise _unwritable(path, _reason(error)) from None
    _sync_directory(path.parent)


def _sync_directory(directory: Path) -> None:
    try:
        handle = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        with suppress(OSError):
            os.fsync(handle)
    finally:
        os.close(handle)


def _reason(error: OSError) -> str:
    return os.strerror(error.errno) if error.errno is not None else type(error).__name__


def _unwritable(path: Path, reason: str) -> UsageError:
    msg = f"the lock cannot be written to {path} ({reason})"
    return UsageError(msg)


def _effective_declarations(
    found: FoundAdapter, source: NormalizedSource
) -> AdapterDeclarations:
    dynamic_fn = getattr(found.adapter, "record_sets_for", None)
    if not callable(dynamic_fn):
        return found.declarations
    with found.checking():
        dynamic = dynamic_fn(source)
        return with_record_sets(found.declarations, dynamic)


def _needs_listed_sources(recipe: Recipe) -> bool:
    for source in recipe.source:
        if source.select is None:
            continue
        sel = source.select
        if source.id == "pubchem":
            if sel.assays is not None and sel.assays.sources is not None:
                return True
            if sel.headings is not None and any(
                isinstance(item, RecipeHeading) and item.sources is not None
                for item in sel.headings
            ):
                return True
            if (
                sel.compounds is not None
                and sel.compounds.headings is not None
                and any(
                    isinstance(item, RecipeHeading) and item.sources is not None
                    for item in sel.compounds.headings
                )
            ):
                return True
        elif (
            source.id == "chembl"
            and sel.query is not None
            and any(q.sources is not None for q in sel.query)
        ):
            return True
    return False


def _build_context(  # noqa: PLR0913 - mirrors _Run._context parts
    source_id: str,
    *,
    declarations: AdapterDeclarations,
    parts: RunParts,
    max_bytes: int | None,
    store: RunStore,
    client: PoliteClient,
) -> RunContext:
    return RunContext(
        source=source_id,
        hosts=declarations.hosts,
        client=client,
        policies=parts.policies,
        blobs=store.blobs,
        clock=parts.clock,
        max_bytes=declarations.ceilings.max_bytes if max_bytes is None else max_bytes,
    )


async def _load_listed(
    found: Mapping[str, FoundAdapter], contexts: Mapping[str, RunContext]
) -> Listed:
    pubchem_sources = None
    chembl_src_ids = None
    for source_id in ("pubchem", "chembl"):
        entry = found.get(source_id)
        if entry is None:
            continue
        loader = getattr(entry.adapter, "load_listed", None)
        if not callable(loader):
            continue
        with entry.checking():
            result = await _awaited(
                loader(contexts[source_id]), "load_listed", source_id
            )
        if type(result) is not Listed:
            msg = f"the adapter of {source_id} did not return a Listed from load_listed"
            raise adapter_defect(msg, source_id)
        if result.pubchem_sources is not None:
            pubchem_sources = result.pubchem_sources
        if result.chembl_src_ids is not None:
            chembl_src_ids = result.chembl_src_ids
    return Listed(pubchem_sources=pubchem_sources, chembl_src_ids=chembl_src_ids)


def _origin(host: str) -> UrlOrigin:
    origin = origin_from_text(host)
    if origin is None:
        msg = "a declared host is the canonical text of an origin"
        raise InternalError(msg)
    return origin


def _origins(declarations: AdapterDeclarations) -> frozenset[UrlOrigin]:
    return frozenset(_origin(host) for host in declarations.hosts)


def _pin(pin: Mapping[str, JsonValue]) -> Pin:
    try:
        return Pin.model_validate(pin)
    except ValidationError:
        msg = "the core resolved a pin that is not a pin"
        raise InternalError(msg) from None


def _declared(declarations: AdapterDeclarations, name: str) -> RecordSetDeclaration:
    declaration = declarations.record_sets.get(name)
    if declaration is None:
        msg = (
            f"the normalized recipe requests {name}, which its adapter does not declare"
        )
        raise InternalError(msg)
    return declaration


def _declared_bytes(plans: Iterable[Plan]) -> int:
    # What the files of every plan declare: their lengths and unpacked sizes.
    return sum(
        (request.size or 0) + request.unpacked
        for plan in plans
        for request in plan.requests
        if request.response_class is ResponseClass.FILE
    )


def _manifest_row(read: Retrieval) -> ManifestRow:
    try:
        return ManifestRow(
            source=read.source,
            kind=ManifestKind(read.kind.value),
            url=read.url,
            raw_sha256=read.raw_sha256,
            content_sha256=read.content_sha256,
            size=read.size,
            content_encoding=read.content_encoding,
            artifact=read.artifact,
            started_at=_timestamp(read.started_at),
            finished_at=_timestamp(read.finished_at),
        )
    except ValidationError:
        msg = "a read of the run breaks a rule of a retrieval manifest's row"
        raise InternalError(msg) from None


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_TIMESTAMP)


def _environment() -> Environment:
    return Environment(
        python=platform_module.python_version(),
        pyarrow=version("pyarrow"),
        sqlite=".".join(str(part) for part in SqliteBuild.linked().version),
        platform=platform_name(sys.platform, platform_module.machine()),
    )


def platform_name(system: str, machine: str) -> str:
    """Name a platform as conda-forge does, such as `linux-64` or `osx-arm64`.

    Args:
        system: The system, as `sys.platform` names it.
        machine: The machine, as `platform.machine` names it.

    Returns:
        The platform's name.

    Examples:
        >>> platform_name("linux", "x86_64")
        'linux-64'
        >>> platform_name("darwin", "arm64")
        'osx-arm64'
        >>> platform_name("linux", "aarch64")
        'linux-aarch64'
    """
    system_name = _SYSTEMS.get(system, system)
    arch = machine.lower()
    if arch in _WIDE:
        arch = "64"
    elif arch in _ARM:
        arch = "arm64" if system_name == "osx" else "aarch64"
    return f"{system_name}-{arch}"
