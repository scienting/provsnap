# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""`gc` and `store rebuild`: the store's upkeep, composed from its parts.

Each opens the store's root as a run does, creating a missing root with
its directories, and hands the store's maintenance the callables that it
takes (ADR 0080, ADR 0087):

- `gc_run` passes `collect_garbage` what reads the referenced set: the
  `raw_sha256` of every row of every retrieval manifest under `snapshots/`,
  each manifest parsed by the core's strict manifest reader. A lock or a
  manifest that cannot be read makes `gc` fail with `store.unusable`,
  exit 7, removing nothing. Its grace period is 14 days unless the caller
  gives another.
- `rebuild_run` passes `rebuild_catalog` the table store's verification of
  a table against the digest it is stored under, so that only a table that
  verifies gets its row.

Both take the store lock exclusively without waiting, and fail with
`store.locked`, exit 7, while a run holds the store.

`user_home` gives the user's home directory to these runs, to `lock`, and
to `verify`. Like the settings, it comes from the environment that the
caller passes, never from the process's own: `HOME`, or with no `HOME` the
user database's entry for the effective user.
"""

import os
import pwd
import random
import sys
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from functools import partial
from pathlib import Path

import anyio
from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core.errors import UsageError
from provsnap._core.manifest import read_manifest
from provsnap._engine.settings import read_settings
from provsnap._store.disk import Access, StoreRoot
from provsnap._store.errors import StoreError
from provsnap._store.files import StoreFiles
from provsnap._store.gc import GRACE_PERIOD
from provsnap._store.layout import (
    DATA_VARIABLE,
    HOME_VARIABLE,
    MACOS,
    store_location,
)
from provsnap._store.maintenance import (
    Collected,
    Rebuilt,
    collect_garbage,
    rebuild_catalog,
)
from provsnap._store.snapshots import referenced_blobs
from provsnap._store.store import RunOptions
from provsnap._store.tables import ParquetTableStore

__all__ = [
    "GRACE_PERIOD",
    "gc_run",
    "manifest_digests",
    "rebuild_run",
    "resolve_home_if_needed",
    "user_home",
]


def user_home(environ: Mapping[str, str]) -> Path:
    """Give the user's home directory, from the environment that is passed.

    Args:
        environ: The environment, as the run's caller passes it.

    Returns:
        `HOME` when the mapping has it and it is not empty, or else the home
        directory of the effective user's entry in the user database.

    Raises:
        UsageError: If the mapping has no `HOME`, and the user database has
            no entry for the effective user, or an entry with no home.
    """
    named = environ.get("HOME")
    if named is not None and named != "":
        return Path(named)
    try:
        entry = pwd.getpwuid(os.geteuid())
    except KeyError:
        entry = None
    if entry is None or not entry.pw_dir:
        msg = (
            "HOME is not set, and the user database has no home directory for the"
            " effective user"
        )
        raise UsageError(msg)
    return Path(entry.pw_dir)


def resolve_home_if_needed(
    environ: Mapping[str, str],
    *,
    platform: str,
    need_host_locks: bool = False,
    host_locks_override: Path | None = None,
) -> Path:
    """Resolve the user's home directory only when default paths depend on it.

    When `PROVSNAP_HOME` (or on non-macOS, an absolute `XDG_DATA_HOME`) sets
    the store location, and host locks either are not used or are set by
    `PROVSNAP_HOST_LOCKS` (or on non-macOS, an absolute `XDG_STATE_HOME`),
    neither `HOME` nor a `/etc/passwd` entry is needed. This allows provsnap
    to run inside containers without a user database entry.

    Args:
        environ: The environment mapping passed by the caller.
        platform: The platform string, as `sys.platform` names it.
        need_host_locks: Whether this operation resolves the host-lock
            directory.
        host_locks_override: An explicit `PROVSNAP_HOST_LOCKS` path, if set.

    Returns:
        The resolved home directory when needed (or when `HOME` is set), or
        `Path("/")` as an unused placeholder when no default path rests on it.
    """
    named_home = environ.get("HOME")
    if named_home is not None and named_home != "":
        return Path(named_home)
    store_named = environ.get(HOME_VARIABLE, "")
    need_store_home = not store_named and (
        platform == MACOS or not Path(environ.get(DATA_VARIABLE, "")).is_absolute()
    )
    need_lock_home = (
        need_host_locks
        and host_locks_override is None
        and (
            platform == MACOS
            or not Path(environ.get("XDG_STATE_HOME", "")).is_absolute()
        )
    )
    if need_store_home or need_lock_home:
        return user_home(environ)
    return Path("/")


def manifest_digests(data: bytes) -> list[str]:
    """Read the blobs that a retrieval manifest lists, which `gc` keeps.

    Args:
        data: The manifest's bytes.

    Returns:
        The `raw_sha256` of each row.

    Raises:
        IntegrityError: If the core's strict manifest reader refuses the
            bytes.
    """
    return [row.raw_sha256 for row in read_manifest(data)]


async def gc_run(
    *,
    environ: Mapping[str, str],
    grace: timedelta = GRACE_PERIOD,
    run_options: RunOptions | None = None,
) -> Collected:
    """Remove the old blobs that no snapshot references, and the old temporaries.

    Args:
        environ: The environment, from which the settings and the store's
            location are read.
        grace: How long a file stays after its last change.
        run_options: The store's disk and catalog settings, or `None` for the
            defaults.

    Returns:
        What was removed.

    Raises:
        StoreLockedError: If a run holds the store.
        StoreUnusableError: If the store, or a lock or manifest under
            `snapshots/`, cannot be read; nothing is then removed.
        StoreError: If the store fails otherwise.
    """
    options = run_options or RunOptions()
    async with _root(environ, options) as (root, location):
        return await collect_garbage(
            root,
            location,
            referenced=partial(
                referenced_blobs,
                root,
                digests=manifest_digests,
                chunk_size=options.chunk_size,
            ),
            clock=SystemClock(),
            grace=grace,
            settings=options.catalog,
        )


async def rebuild_run(
    *, environ: Mapping[str, str], run_options: RunOptions | None = None
) -> Rebuilt:
    """Rebuild the store's catalog from its files.

    Args:
        environ: The environment, from which the settings and the store's
            location are read.
        run_options: The store's disk and catalog settings, or `None` for the
            defaults.

    Returns:
        How many blobs, tables, and snapshots the new catalog indexes, and
        each entry skipped.

    Raises:
        StoreLockedError: If a run holds the store.
        StoreError: If the store cannot be rebuilt.
    """
    options = run_options or RunOptions()
    source = random.SystemRandom()
    async with _root(environ, options) as (root, location):
        files = StoreFiles(root, source, chunk_size=options.chunk_size)
        tables = ParquetTableStore(files, close_grace=options.close_grace)
        return await rebuild_catalog(
            root,
            location,
            clock=SystemClock(),
            source=source,
            verify_table=tables.verify_table,
            settings=options.catalog,
        )


@asynccontextmanager
async def _root(
    environ: Mapping[str, str], options: RunOptions
) -> AsyncGenerator[tuple[StoreRoot, Path]]:
    # The store's root, open and checked, with its directories, and closed on
    # every way out within the grace of a canceled run.
    settings = read_settings(environ)
    home = resolve_home_if_needed(environ, platform=sys.platform)
    location = store_location(environ, sys.platform, home)
    access = Access(user=os.geteuid(), shared=settings.store_shared)
    disk = options.disk

    def opened() -> StoreRoot:
        root = StoreRoot.open(disk, location, access)
        try:
            StoreFiles(root, random.SystemRandom()).check_directories(create=True)
        except BaseException:
            with suppress(StoreError):
                root.close()
            raise
        return root

    root = await to_thread.run_sync(opened)
    try:
        yield root, location
    finally:
        with anyio.move_on_after(options.close_grace, shield=True):
            await to_thread.run_sync(root.close, abandon_on_cancel=True)
