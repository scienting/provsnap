# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A kill at each write step of `lock` leaves a store that the next `lock` mends.

Each test runs the engine's `lock_run` on the exit recipe in a child process
with a new and empty home, state directory, and store, and the network guard
of the session. The child opens the run's store with a `RunOptions` whose
disk is the scripted disk of `fakes.disk` over the system's. The catalog's
connection is a class of the child's own. The child lowers the sort limit
to one byte, so that each record set's rows go through a sorted run before
its table is written. It sends itself `SIGKILL` at one step (`Point`):

- A sorted run's creation.
- A table's promotion: its creation, its sync, and its rename, before the
  rename and once it is done.
- Its record-set row in the catalog.
- The retrieval manifest's placement: its creation, its sync, and its
  rename.
- The lock's placement: its creation, its sync, its rename, and the link to
  the run's journal.
- The snapshot's rows in the catalog.

Each is a step that creates, syncs, renames, or links an entry, or a
statement of the catalog, and never a write of bytes. Before the kill, the
child says `killing`, with the point and the entry or statement that it
lands on, so each test asserts that its point was reached. The child acts at
the first call that matches its point, so where the kill lands is fixed.

The test then checks the store as the kill left it, with the temporaries of
a write allowed. It runs `python -m provsnap lock` on the same recipe in the
same home. The new lock's snapshot ID must equal that of a lock of the
recipe that nothing killed, in a home of its own. The store must still be
one that `storecheck` accepts, and `tablecheck` must find no violation in
the new lock and the store. Each test runs on asyncio and on trio.
"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, override

import anyio
import pytest

from fakes.disk import Run, ScriptedDisk, Step
from fault.harness import HANG_GUARD
from fault.test_engine_interrupt import (
    ROOT,
    child_environment,
    json_object,
    run_provsnap,
)
from provsnap._store.catalog import CatalogSettings
from provsnap._store.disk import SystemDisk
from provsnap._store.layout import JOURNAL_NAME
from provsnap._store.store import RunOptions
from storecheck import Temporary, check_store
from tablecheck import check_tables

EXIT = ROOT / "tests" / "exit"
"""The directory of the exit recipe and its ID file."""

RECIPE = EXIT / "recipe.toml"
"""The exit recipe: both of the fixture's record sets, with an ID file."""

LOWERED_SORT_LIMIT = 1
"""The sort limit of the killed runs, in bytes, under which every batch of
rows is spilled to a sorted run."""

COMMAND = "from fault.test_engine_kills import child; raise SystemExit(child())"
"""What a killed child runs, with its point and backend as its arguments."""

WRITE_TEMPORARIES = (
    Temporary.PARTIAL,
    Temporary.PUT,
    Temporary.TABLE,
    Temporary.RUN,
    Temporary.MANIFEST,
    Temporary.SNAPSHOT,
)
"""The temporaries that a run killed in the middle of its writes may leave."""

BACKENDS = ("asyncio", "trio")
"""The event-loop backends that each killed run runs on."""


class Point(StrEnum):
    """Where a child kills its run."""

    SORTED_RUN_CREATE = "sorted-run-create"
    TABLE_CREATE = "table-create"
    TABLE_SYNC = "table-sync"
    TABLE_RENAME = "table-rename"
    TABLE_RENAMED = "table-renamed"
    RECORD_SET_ROW = "record-set-row"
    MANIFEST_CREATE = "manifest-create"
    MANIFEST_SYNC = "manifest-sync"
    MANIFEST_RENAME = "manifest-rename"
    LOCK_CREATE = "lock-create"
    LOCK_SYNC = "lock-sync"
    LOCK_RENAME = "lock-rename"
    JOURNAL_LINK = "journal-link"
    SNAPSHOT_ROW = "snapshot-row"
    SNAPSHOT_RECORD_SET_ROWS = "snapshot-record-set-rows"


@dataclass(frozen=True, slots=True)
class OnDisk:
    """A kill at a call of the store's disk seam.

    Attributes:
        step: The call.
        prefix: The start of the name of the entry that it reaches, such as a
            temporary's kind and its hyphen.
        after: Whether the kill comes once the call has returned.
    """

    step: Step
    prefix: str
    after: bool = False


@dataclass(frozen=True, slots=True)
class OnStatement:
    """A kill at a statement of the catalog.

    Attributes:
        prefix: The start of the statement's SQL.
        after: Whether the kill comes once the statement has run.
    """

    prefix: str
    after: bool = False


POINTS: dict[Point, OnDisk | OnStatement] = {
    Point.SORTED_RUN_CREATE: OnDisk(Step.CREATE_FILE, "run-"),
    Point.TABLE_CREATE: OnDisk(Step.CREATE_FILE, "table-"),
    Point.TABLE_SYNC: OnDisk(Step.SYNC, "table-"),
    Point.TABLE_RENAME: OnDisk(Step.RENAME, "table-"),
    Point.TABLE_RENAMED: OnDisk(Step.RENAME, "table-", after=True),
    Point.RECORD_SET_ROW: OnStatement("INSERT INTO record_sets"),
    Point.MANIFEST_CREATE: OnDisk(Step.CREATE_FILE, "manifest-"),
    Point.MANIFEST_SYNC: OnDisk(Step.SYNC, "manifest-"),
    Point.MANIFEST_RENAME: OnDisk(Step.RENAME, "manifest-"),
    Point.LOCK_CREATE: OnDisk(Step.CREATE_FILE, "snapshot-"),
    Point.LOCK_SYNC: OnDisk(Step.SYNC, "snapshot-"),
    Point.LOCK_RENAME: OnDisk(Step.RENAME, "snapshot-"),
    Point.JOURNAL_LINK: OnDisk(Step.LINK, JOURNAL_NAME),
    Point.SNAPSHOT_ROW: OnStatement("INSERT INTO snapshots", after=True),
    Point.SNAPSHOT_RECORD_SET_ROWS: OnStatement("INSERT INTO snapshot_record_sets"),
}
"""Each point's step and the entry or statement that it must reach."""

_SAYING = threading.Lock()


def say(kind: str, **fields: object) -> None:
    """Write one line of JSON for the test, and flush it at once.

    Args:
        kind: What the line says, as its `event`.
        **fields: What it holds besides.
    """
    with _SAYING:
        sys.stdout.write(json.dumps({"event": kind, **fields}) + "\n")
        sys.stdout.flush()


def _killing(point: Point, reached: str) -> None:
    # Says where the kill lands, then ends the process.
    say("killing", point=point.value, reached=reached)
    os.kill(os.getpid(), signal.SIGKILL)


def _arm_disk(point: Point, rule: OnDisk, disk: ScriptedDisk) -> None:
    reached: list[str] = []

    def match(name: str) -> bool:
        # Keeps the entry of the first call that matches, the one killed at.
        hit = name.startswith(rule.prefix)
        if hit and not reached:
            reached.append(name)
        return hit

    def kill() -> None:
        _killing(point, f"{rule.step} {reached[0]}")

    disk.on(rule.step, Run(kill), match=match, after=rule.after)


def _killing_connection(point: Point, rule: OnStatement) -> type[sqlite3.Connection]:
    def reached(sql: str) -> bool:
        return sql.startswith(rule.prefix)

    class Killing(sqlite3.Connection):
        """A connection that kills the process at the point's statement."""

        @override
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if reached(sql) and not rule.after:
                _killing(point, sql)
            cursor = super().execute(sql, parameters)
            if reached(sql) and rule.after:
                _killing(point, sql)
            return cursor

        @override
        def executemany(self, sql: str, parameters: Iterable[Any], /) -> sqlite3.Cursor:
            if reached(sql) and not rule.after:
                _killing(point, sql)
            cursor = super().executemany(sql, parameters)
            if reached(sql) and rule.after:
                _killing(point, sql)
            return cursor

    return Killing


def child() -> int:
    """Lock the exit recipe through `lock_run` until the kill, and say where it lands.

    Its arguments are the point, the backend, and the output path. It says
    `done` if the run ends without reaching its point.

    Returns:
        0, though the kill ends it first.
    """
    # Imported where it runs: only the child runs the engine's pipeline.
    from provsnap._engine.api import lock_run  # noqa: PLC0415 - see the comment above

    name, backend, output = sys.argv[1:]
    point = Point(name)
    rule = POINTS[point]
    disk = ScriptedDisk(SystemDisk())
    catalog = None
    if isinstance(rule, OnDisk):
        _arm_disk(point, rule, disk)
    else:
        catalog = CatalogSettings(factory=_killing_connection(point, rule))
    options = RunOptions(disk=disk, catalog=catalog)

    async def work() -> None:
        await lock_run(
            RECIPE,
            environ=dict(os.environ),
            output=Path(output),
            run_options=options,
            sort_limit=LOWERED_SORT_LIMIT,
        )

    anyio.run(work, backend=backend)
    say("done")
    return 0


def _killed(base: Path, point: Point, backend: str) -> dict[str, object]:
    # Runs the child to its kill, and returns its last line.
    # The command is this interpreter running the fixed code above, with the
    # test's own point, backend, and output path.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [
            sys.executable,
            "-c",
            COMMAND,
            point.value,
            backend,
            str(base / "killed.lock"),
        ],
        env=child_environment(base),
        cwd=base,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HANG_GUARD,
        check=False,
    )
    lines = done.stdout.splitlines()
    assert lines, done.stderr
    last = json_object(json.loads(lines[-1]))
    assert last["event"] == "killing", (last, done.stderr)
    assert done.returncode == -signal.SIGKILL
    return last


def _snapshot_id(lock: Path) -> str:
    found = json_object(json.loads(lock.read_bytes()))["snapshot_id"]
    assert isinstance(found, str)
    return found


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The snapshot ID of the exit recipe, from a lock in a home of its own.

    Args:
        tmp_path_factory: Makes the lock's own directory.

    Returns:
        The ID.
    """
    base = tmp_path_factory.mktemp("reference")
    lock = base / "reference.lock"
    done = run_provsnap(base, ["lock", str(RECIPE), "--output", str(lock)])
    assert done.returncode == 0, done.stderr
    return _snapshot_id(lock)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("point", list(Point))
def test_a_kill_at_a_write_step_of_lock_leaves_a_store_that_the_next_lock_mends(
    tmp_path: Path, point: Point, backend: str, reference: str
) -> None:
    """The kill lands at its point; the witnesses accept the store, and the ID holds."""
    said = _killed(tmp_path, point, backend)
    assert said["point"] == point.value
    rule = POINTS[point]
    reached = said["reached"]
    assert isinstance(reached, str)
    if isinstance(rule, OnDisk):
        step, entry = reached.split(" ", 1)
        assert (step, entry.startswith(rule.prefix)) == (rule.step.value, True)
    else:
        assert reached.startswith(rule.prefix)
    store = tmp_path / "store"
    assert check_store(store, temporaries=WRITE_TEMPORARIES, root_created=True) == []
    lock = tmp_path / "next.lock"
    done = run_provsnap(tmp_path, ["lock", str(RECIPE), "--output", str(lock)])
    assert done.returncode == 0, done.stderr
    assert _snapshot_id(lock) == reference
    assert check_store(store, temporaries=WRITE_TEMPORARIES, root_created=True) == []
    assert check_tables(lock, store) == []


def test_the_points_stop_at_create_sync_rename_link_and_statement_steps() -> None:
    """Each point has its rule, and together they reach each kind of step."""
    assert set(POINTS) == set(Point)
    disk_steps = {rule.step for rule in POINTS.values() if isinstance(rule, OnDisk)}
    assert disk_steps == {Step.CREATE_FILE, Step.SYNC, Step.RENAME, Step.LINK}
    assert any(isinstance(rule, OnStatement) for rule in POINTS.values())
