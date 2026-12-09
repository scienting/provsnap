# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the `lock` run, `provsnap._engine.locking` (ADR 0089).

Each test runs the whole pipeline, `run_lock`, in a home of its own: a
temporary directory with the user's home, the state directory, the store,
and a working directory, read from an environment that the test builds, never
the process's. The run's parts are the process's own, with three
exceptions. The stored time of each limit group is in memory, the politeness
state is the test's own, and the policies' default rate is high enough that
the run never waits on it. The fixture adapter's origin is served by the fixture
server, over the package's data or a copy of it that a test changes; a test
plugin's origin is served by `Served`, a transport of the test's own.

A test plugin is installed as an installer would: a `.dist-info` directory
with its metadata and `entry_points.txt` on a temporary `sys.path`, beside
the plugin's module. A built-in adapter that breaks a rule is a subclass of
the fixture adapter, given to the run through `RunParts.built_ins`.
"""

import dataclasses
import hashlib
import itertools
import json
import os
import pwd
import random
import shutil
import sys
from collections import Counter
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Generator,
    Iterator,
    Mapping,
)
from contextlib import (
    AbstractAsyncContextManager,
    aclosing,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from pathlib import Path
from types import ModuleType
from typing import override

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from exact_errors import raises_exactly, untyped

from fakes.disk import ScriptedDisk
from fakes.stored_time import InMemoryStoredTime
from provsnap._clock import SystemClock
from provsnap._core.errors import (
    DuplicateRecordIdError,
    InputFileRefusedError,
    InternalError,
    InvalidRecordIdError,
    InvalidUnicodeError,
    NestingTooDeepError,
    PlanOverCeilingError,
    PluginInvalidError,
    ProvsnapError,
    UsageError,
)
from provsnap._core.lock import Lock
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._engine.api import one_of
from provsnap._engine.discovery import ENTRY_POINT_GROUP, BuiltIn
from provsnap._engine.fixture_server import FIXTURE_HOST, FIXTURE_ORIGIN, FixtureServer
from provsnap._engine.locking import (
    FIXTURE_DATA,
    LockResult,
    RunParts,
    run_lock,
    system_parts,
)
from provsnap._engine.settings import read_settings
from provsnap._engine.tagging import LicenseTagger
from provsnap._engine.verifying import verify_run
from provsnap._net.errors import (
    CeilingExceededError,
    RedirectRefusedError,
    SettingUnusableError,
    UrlNotAllowedError,
)
from provsnap._net.limiter import Politeness
from provsnap._net.policy import (
    DefaultPolicy,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    OffHours,
    PolicyTable,
)
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    Clock,
    ContentEncoding,
    Headers,
    Request,
    Response,
    Transport,
)
from provsnap._store.disk import Access, SystemDisk
from provsnap._store.errors import BlobMismatchError, NoSpaceError
from provsnap._store.layout import blob_path, table_path
from provsnap._store.store import RunOptions
from provsnap.cli.failures import exit_status
from provsnap.sources import (
    AdapterContext,
    Ceilings,
    NormalizedSource,
    Pin,
    Plan,
    Retrieved,
)
from provsnap.sources.fixture import FixtureAdapter

pytestmark = pytest.mark.anyio

FAST = PolicyTable(groups=(), default=DefaultPolicy(rate=1000.0, connections=4))
"""Policies under which no request of a test waits for its group's rate."""

RECIPE = """\
name = "fixture-demo"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids_file = "ids.txt"
record_sets = ["items", "notes"]
"""
"""The fixture's recipe: both record sets, and a removed and an absent ID."""

IDS = "a001\na002\na000\nz999\n"
"""The recipe's ID file: two items, the removed `a000`, and the absent `z999`."""

DEMO_HOST = "https://data.example.org"
"""The origin that a test plugin declares."""

DEMO_ORIGIN = UrlOrigin("data.example.org")

DEMO_RECIPE = """\
name = "demo"
version = "1"

[[source]]
id = "demo"
as_of = 2026-05-01

[source.select]
ids = ["ab12", "cd34"]
"""
"""A recipe that names a test plugin's source alone."""

BOTH_RECIPE = (
    RECIPE
    + """
[[source]]
id = "demo"
as_of = 2026-05-01

[source.select]
ids = ["ab12", "cd34"]
"""
)
"""A recipe that names the fixture and a test plugin's source."""

ITEMS_URL = f"{FIXTURE_HOST}/items-2026.1.jsonl.gz"
"""The URL of the fixture's items file for the release that the recipe pins."""

PLANNING_TARGETS = ["/releases.json", "/index-2026.1.json"]
"""The targets of the fixture's planning reads, in order."""

UNVERIFIED = "LicenseRef-provsnap-unverified"

_STRINGS = {"fixture.items": "name", "fixture.notes": "text"}
"""A string column of each of the fixture's record sets, not a hashed key."""


@dataclass
class World:
    """A home of a test's own: the user's home, the state, the store, and work."""

    base: Path
    policies: PolicyTable = FAST
    local: dict[UrlOrigin, Transport] = field(default_factory=dict)
    built_ins: Mapping[str, BuiltIn] | None = None
    clock: Clock | None = None

    def __post_init__(self) -> None:
        """Make the home's directories, all but the store, which a run makes."""
        for name in ("home", "state", "work"):
            (self.base / name).mkdir(parents=True, exist_ok=True)
        self.local.setdefault(FIXTURE_ORIGIN, FixtureServer(FIXTURE_DATA))

    @property
    def environ(self) -> dict[str, str]:
        """The environment of a run in this home."""
        return {
            "HOME": str(self.base / "home"),
            "XDG_STATE_HOME": str(self.base / "state"),
            "PROVSNAP_HOME": str(self.store),
        }

    @property
    def store(self) -> Path:
        """The store's root."""
        return self.base / "store"

    @property
    def output(self) -> Path:
        """Where a run writes its lock."""
        return self.base / "work" / "snapshot.lock"

    def recipe(self, text: str = RECIPE, ids: str = IDS) -> Path:
        """Write a recipe and its ID file in the working directory.

        Args:
            text: The recipe.
            ids: The ID file's text.

        Returns:
            The recipe's path.
        """
        (self.base / "work" / "ids.txt").write_text(ids, encoding="utf-8")
        path = self.base / "work" / "recipe.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def parts(self) -> RunParts:
        """The parts of a run in this home.

        Returns:
            The parts.
        """
        extra = {} if self.built_ins is None else {"built_ins": self.built_ins}
        return RunParts(
            clock=SystemClock() if self.clock is None else self.clock,
            stored=InMemoryStoredTime(),
            politeness=Politeness(),
            source=random.SystemRandom(),
            policies=self.policies,
            local=dict(self.local),
            platform=sys.platform,
            home=self.base / "home",
            access=Access(user=os.geteuid(), shared=False),
            **extra,
        )

    async def lock(  # noqa: PLR0913 - the run's options, each a keyword after the recipe
        self,
        recipe: Path | None = None,
        *,
        max_requests: Mapping[str, int] | None = None,
        max_bytes: int | None = None,
        notices: list[str] | None = None,
        variables: Mapping[str, str] | None = None,
        run_options: RunOptions | None = None,
        output: Path | None = None,
    ) -> LockResult:
        """Run `lock` in this home, with one error in place of a group.

        Args:
            recipe: The recipe; the fixture's by default.
            max_requests: The run's request ceilings.
            max_bytes: The run's byte ceiling.
            notices: Where each notice goes as it happens.
            variables: Variables that the run's environment has besides the
                home's.
            run_options: How the store is opened; the defaults when `None`.
            output: The file to write the lock to; `output` by default.

        Returns:
            The run's result.
        """
        path = self.recipe() if recipe is None else recipe
        environ = {**self.environ, **(variables or {})}
        return await one_of(
            lambda: run_lock(
                path,
                environ=environ,
                settings=read_settings(environ),
                parts=self.parts(),
                output=self.output if output is None else output,
                max_requests=max_requests,
                max_bytes=max_bytes,
                run_options=run_options,
                notice=None if notices is None else notices.append,
            )
        )

    def read(self) -> Lock:
        """Read the lock that the last run wrote.

        Returns:
            The lock.
        """
        return read_lock(self.output.read_bytes())

    def journal(self) -> list[dict[str, object]]:
        """Read the events of the store's one run.

        Returns:
            The events, after the journal's header.
        """
        (path,) = (self.store / "runs").glob("*/run.jsonl")
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines[1:]]

    def sent(self) -> list[str]:
        """The targets of the store's one run's attempts, in order.

        Returns:
            The targets.
        """
        return [
            str(event["target"])
            for event in self.journal()
            if event["kind"] == "attempt"
        ]

    def tables(self) -> list[Path]:
        """The stored tables' directories.

        Returns:
            The directories, sorted.
        """
        tables = self.store / "tables"
        return sorted(tables.iterdir()) if tables.exists() else []


def _module(**attributes: object) -> ModuleType:
    module = ModuleType("provsnap_test_built_ins")
    for name, value in attributes.items():
        setattr(module, name, value)
    return module


def built_in(adapter: type) -> dict[str, BuiltIn]:
    """Make a subclass of the fixture adapter the run's built-in `fixture`.

    Args:
        adapter: The class.

    Returns:
        The table of built-in adapters, by source ID.
    """
    module = _module(Adapter=adapter)
    return {"fixture": BuiltIn(lambda: module, "Adapter")}


class Served:
    """A transport that answers `GET` for one origin from bodies in memory.

    A path with a redirect answers 302 to its location; one with a body
    answers 200 with it, and any other path 404. Each URL it was sent is
    recorded.
    """

    def __init__(
        self,
        origin: UrlOrigin,
        bodies: Mapping[str, bytes],
        redirects: Mapping[str, str] | None = None,
    ) -> None:
        """Serve the bodies and redirects, by path.

        Args:
            origin: The origin.
            bodies: Each path's body.
            redirects: Each path's location.
        """
        self._origins = frozenset({origin})
        self._bodies = dict(bodies)
        self._redirects = dict(redirects or {})
        self.sent: list[str] = []

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Answer one request.

        Args:
            request: The request.

        Returns:
            A context that yields the answer.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        url = parse_url(request.url, self._origins)
        self.sent.append(url.text)
        location = self._redirects.get(url.path)
        body = self._bodies.get(url.path)
        if location is not None:
            status, fields, data = 302, (("Location", location),), b""
        elif body is None:
            status, fields, data = 404, (), b""
        else:
            status, fields, data = 200, (), body
        yield Response(
            status=status,
            headers=Headers((("Content-Length", str(len(data))), *fields)),
            content_encoding=ContentEncoding.IDENTITY,
            body=_chunks(data),
            attempts_used=1,
            url=url.text,
        )


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    if data:
        yield data


DEMO = '''\
import json

import pyarrow as pa

from provsnap.sources import (
    BaseAdapter,
    Ceilings,
    ColumnRole,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Release,
    Resolution,
    ResponseClass,
    SelectionRule,
)

HOST = "https://data.example.org"
SCHEMA = pa.schema([
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32()),
    pa.field("_public_precision", pa.string(), nullable=False),
    pa.field("item", pa.string(), nullable=False),
])


class Demo(BaseAdapter):
    """A plugin's adapter: one API read of the items, as JSON strings."""

    id = "demo"
    hosts = (HOST,)
    normalize_version = 1
    record_sets = {
        "demo.items": RecordSetDeclaration(
            schema=SCHEMA,
            roles={
                "_id": ColumnRole(role="key"),
                "_public_on": ColumnRole(
                    role="date.public", basis="first_public", bound="exact",
                    accession=True,
                ),
            },
            hashed=frozenset(SCHEMA.names),
            id_prefix="demo.item",
            tier="forward",
            inputs="observed",
            selected_by="item",
        ),
    }
    selection = SelectionRule(
        parts=frozenset({"ids", "record_sets"}),
        id_pattern="^[a-z0-9]{4}$",
        default_record_sets=frozenset({"items"}),
    )
    ceilings = Ceilings(max_requests={HOST: 10}, max_bytes=1 << 20)

    async def resolve(self, context, source):
        return Resolution(
            releases=(
                Release(release="2026.1", date="2026-01-01"),
                Release(release="2026.2", date="2026-06-01"),
            ),
            upstream_state="v1",
        )

    async def plan(self, context, source, pin):
        return Plan(
            requests=(
                PlannedRequest(
                    url=HOST + "/items.json",
                    response_class=ResponseClass.API,
                    normalized=True,
                ),
            ),
            missing={},
        )

    async def normalize(self, context, source, retrieved):
        items = json.loads(retrieved.body)
        yield "demo.items", self.batch(items)

    def batch(self, items):
        return pa.RecordBatch.from_pylist(
            [
                {
                    "_id": "demo.item:" + item,
                    "_public_on": None,
                    "_public_precision": "unknown",
                    "item": item,
                }
                for item in items
            ],
            schema=SCHEMA,
        )
'''
"""The module of a test plugin's base class, `Demo`, which works as it is."""

DEMO_ITEMS = json.dumps(["ab12", "cd34"]).encode()
"""The body that a test plugin's one request reads."""

_TOKENS = itertools.count()


@dataclass
class Site:
    """A directory on `sys.path` where a test installs plugins."""

    path: Path
    token: str

    def plugin(
        self,
        body: str = "class Adapter(Demo):\n    pass\n",
        *,
        distribution: str = "demo-plugin",
        version: str = "1.5",
    ) -> str:
        """Install a distribution whose one plugin serves the source `demo`.

        Args:
            body: The module's source after the import of `Demo`, which
                defines `Adapter`.
            distribution: The distribution's name.
            version: Its version.

        Returns:
            The plugin module's name.
        """
        stem = f"plugin_{len(list(self.path.glob('*.dist-info')))}"
        name = f"provsnap_test_{stem}_{self.token}"
        base = f"provsnap_test_demo_{self.token}"
        (self.path / f"{name}.py").write_text(
            f"from {base} import Demo\n{body}", encoding="utf-8"
        )
        info = self.path / f"{name}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n",
            encoding="utf-8",
        )
        (info / "entry_points.txt").write_text(
            f"[{ENTRY_POINT_GROUP}]\ndemo = {name}:Adapter\n", encoding="utf-8"
        )
        return name


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """A directory on `sys.path`, with the plugins' base module and no plugin."""
    token = f"{next(_TOKENS)}"
    path = tmp_path / "site"
    path.mkdir()
    (path / f"provsnap_test_demo_{token}.py").write_text(DEMO, encoding="utf-8")
    monkeypatch.syspath_prepend(str(path))
    before = set(sys.modules)
    yield Site(path, token)
    for name in set(sys.modules) - before:
        if name.startswith("provsnap_test_"):
            del sys.modules[name]


def demo_world(base: Path, **redirects: str) -> World:
    """A home whose runs reach a test plugin's origin through `Served`.

    Args:
        base: The home's directory.
        redirects: Each path's location, a path with its leading `/` and
            underscores for dots, as in `items_json`.

    Returns:
        The home.
    """
    served = Served(
        DEMO_ORIGIN,
        {"/items.json": DEMO_ITEMS},
        {f"/{path.replace('_', '.')}": url for path, url in redirects.items()},
    )
    return World(base, local={DEMO_ORIGIN: served})


def not_utf8(batch: pa.RecordBatch, column: str) -> pa.RecordBatch:
    """Give a batch whose string column holds bytes that are not UTF-8.

    Args:
        batch: The batch.
        column: The string column to replace.

    Returns:
        The batch, with each value of the column the byte 0xFF, viewed as a
        string without a check.
    """
    index = batch.schema.get_field_index(column)
    values = pa.array([b"\xff"] * batch.num_rows, type=pa.binary()).view(pa.string())
    return batch.set_column(index, batch.schema.field(index), values)


class Rewriting(FixtureAdapter):
    """The fixture adapter, with each pair that `normalize` yields rewritten."""

    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        """Rewrite one pair.

        Args:
            name: The record set's name.
            batch: The batch.

        Returns:
            What `normalize` yields in its place.
        """
        return name, batch

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Yield each pair of the fixture's `normalize`, rewritten.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized.
            retrieved: The artifact.

        Yields:
            Each pair, rewritten.
        """
        # The fixture's `normalize` is an async generator, which closes.
        pairs: AsyncGenerator[tuple[str, pa.RecordBatch]] = untyped(
            super().normalize(context, source, retrieved)
        )
        async with aclosing(pairs) as inner:
            async for name, batch in inner:
                yield untyped(self.rewrite(name, batch))


class NotUtf8(Rewriting):
    """Each batch's free-text column holds bytes that are not UTF-8."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        return name, not_utf8(batch, _STRINGS[name])


@contextmanager
def raises_exiting(
    error: type[ProvsnapError], message: str, status: int
) -> Generator[None]:
    """Expect what `raises_exactly` expects, from an error that exits `status`.

    A data error's exit comes from the origin that the run attaches, which
    its class does not fix.

    Args:
        error: The class of the error; a subclass does not count.
        message: The whole message.
        status: The exit status.

    Yields:
        Nothing; the block runs inside.
    """
    with pytest.raises(error) as caught:
        yield
    assert (type(caught.value), str(caught.value)) == (error, message)
    assert exit_status(caught.value) == status


def flip(path: Path, at: int = -1) -> None:
    """Flip the lowest bit of one byte of a file that the store made read-only.

    Args:
        path: The file.
        at: The byte's offset; the last byte by default.
    """
    path.chmod(0o600)
    data = bytearray(path.read_bytes())
    data[at] ^= 1
    path.write_bytes(bytes(data))
    path.chmod(0o444)


# The fixture's run.


def test_the_fixture_adapter_declares_the_fixture_server_s_origin() -> None:
    """The adapter's one host is the origin that the fixture server answers."""
    assert FixtureAdapter.hosts == (FIXTURE_HOST,)


async def test_a_fixture_run_writes_its_lock(tmp_path: Path) -> None:
    """The lock is written, read back, and stored, with the selection accounted."""
    world = World(tmp_path)
    result = await world.lock()
    lock = world.read()
    assert result == LockResult(
        snapshot_id=lock.snapshot_id,
        output=world.output,
        verdict="ok",
        reason_codes=(),
        healed=(),
        notices=(),
    )
    stored = world.store / "snapshots" / lock.snapshot_id.removeprefix("sha256:")
    assert (stored / "snapshot.lock").read_bytes() == world.output.read_bytes()
    (source,) = lock.content.sources
    assert source.pin.model_dump() == {
        "kind": "as_of",
        "as_of": "2026-05-01",
        "release": "2026.1",
    }
    assert [(entry.id, entry.reason) for entry in source.select.missing or ()] == [
        ("a000", "removed"),
        ("z999", "not_found"),
    ]
    assert [entry.records for entry in lock.content.record_sets] == [2, 2]
    assert [entry.name for entry in lock.content.artifacts] == ["items-2026.1.jsonl.gz"]
    assert world.sent() == [*PLANNING_TARGETS, "/items-2026.1.jsonl.gz", "/notes.json"]
    assert not list(world.output.parent.glob(".snapshot.lock.*"))


async def test_a_fixture_run_s_journal_holds_one_opened_event(tmp_path: Path) -> None:
    """One client serves the run, so its journal opens once and closes once."""
    world = World(tmp_path)
    await world.lock()
    kinds = Counter(event["kind"] for event in world.journal())
    assert (kinds["opened"], kinds["closed"]) == (1, 1)


async def test_a_lock_records_the_run_s_context(tmp_path: Path) -> None:
    """The adapter's provenance, the manifest's name, and the retrieval."""
    world = World(tmp_path)
    await world.lock()
    context = world.read().context
    (adapter,) = context.adapters
    assert (adapter.id, adapter.distribution) == ("fixture", "provsnap")
    assert context.tool.name == "provsnap"
    manifest = context.retrieval_manifest
    assert manifest is not None
    assert manifest.rows == 4
    (retrieval,) = context.retrievals
    assert (retrieval.source, retrieval.upstream_state) == ("fixture", "serial 2")
    assert retrieval.started_at <= retrieval.finished_at


async def test_a_repeated_lock_gives_the_same_id(tmp_path: Path) -> None:
    """A second run in the same store reads the same bytes and pins the same."""
    world = World(tmp_path)
    first = await world.lock()
    second = await world.lock()
    assert second.snapshot_id == first.snapshot_id


def test_the_parts_of_a_run_take_no_home_from_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no `HOME` passed, the user database's home, not the process's `HOME`."""
    monkeypatch.setenv("HOME", str(tmp_path / "process"))
    environ = {"XDG_STATE_HOME": str(tmp_path / "state")}
    parts = system_parts(environ, read_settings(environ))
    assert parts.home == Path(pwd.getpwuid(os.geteuid()).pw_dir)
    assert parts.home != tmp_path / "process"


async def test_the_lock_goes_to_the_working_directory_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no output named, `snapshot.lock` in the working directory."""
    world = World(tmp_path)
    recipe = world.recipe()
    monkeypatch.chdir(tmp_path / "work")
    result = await one_of(
        lambda: run_lock(
            recipe,
            environ=world.environ,
            settings=read_settings(world.environ),
            parts=world.parts(),
        )
    )
    assert result.output == Path("snapshot.lock")
    assert read_lock(world.output.read_bytes()).snapshot_id == result.snapshot_id


@pytest.mark.parametrize(
    ("name", "reason", "before"),
    [
        (".", "the path names no file", True),
        ("/", "the path names no file", True),
        ("work/..", "the path names no file", True),
        ("work", "Is a directory", True),
        ("missing/snapshot.lock", "No such file or directory", False),
        ("nul\0.lock", "the path names no file", False),
    ],
)
async def test_a_lock_that_cannot_be_written_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    reason: str,
    *,
    before: bool,
) -> None:
    """Exit 2, naming the path and the reason, and no temporary file is left.

    A path that names no file, or names a directory, is refused before the
    store is made; any other reason is found as the lock is written.
    """
    world = World(tmp_path)
    monkeypatch.chdir(tmp_path)
    output = Path(name)
    with raises_exactly(
        UsageError, f"the lock cannot be written to {output} ({reason})"
    ):
        await world.lock(output=output)
    assert world.store.exists() is not before
    assert _temporaries(tmp_path) == []


def _temporaries(base: Path) -> list[Path]:
    # The temporary files of a lock's write, anywhere under the home.
    return list(base.rglob(".*.tmp"))


async def test_a_lock_replaces_an_older_file(tmp_path: Path) -> None:
    """The old file is replaced whole, through a rename."""
    world = World(tmp_path)
    world.output.write_text("old\n", encoding="utf-8")
    await world.lock()
    assert world.read().content.name == "fixture-demo"


async def test_a_recipe_that_cannot_be_read_stops_the_run_before_the_store(
    tmp_path: Path,
) -> None:
    """A recipe that does not exist: the user's input, and no store is made."""
    world = World(tmp_path)
    missing = tmp_path / "work" / "missing.toml"
    with raises_exactly(
        InputFileRefusedError, f"the recipe '{missing}' is refused: it does not exist"
    ):
        await world.lock(missing)
    assert not world.store.exists()
    assert not world.output.exists()


async def test_an_id_file_that_is_not_utf_8_is_the_user_s_input(
    tmp_path: Path,
) -> None:
    """A data error in a file that the recipe names: exit 2, before the store."""
    world = World(tmp_path)
    recipe = world.recipe()
    (tmp_path / "work" / "ids.txt").write_bytes(b"a001\n\xff\n")
    with raises_exiting(
        InvalidUnicodeError,
        "the ID file 'ids.txt' is not well-formed UTF-8 at offset 5, on line 2",
        2,
    ):
        await world.lock(recipe)
    assert not world.store.exists()


async def test_a_bad_certificate_setting_stops_the_run_before_the_store(
    tmp_path: Path,
) -> None:
    """The transport is built before the store opens, so no store is made."""
    world = World(tmp_path)
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate\n", encoding="utf-8")
    with raises_exactly(
        SettingUnusableError,
        "the certificates in SSL_CERT_FILE cannot be used: it holds no certificate"
        " that loads",
    ):
        await world.lock(variables={"SSL_CERT_FILE": str(bad)})
    assert not world.store.exists()
    assert not world.output.exists()


# Content: the recipe and the data decide it, never the run's time, home, or URLs.

CANARY = "c4n4ry"
"""A canary that a run places in its home's path and its URLs' paths."""

CANARY_TIME = datetime(2061, 8, 17, 13, 57, 41, tzinfo=UTC)
"""The wall time at which a run with canaries starts."""


class Shifted(SystemClock):
    """The system's clock, whose wall time starts at a time that the test sets."""

    def __init__(self, start: datetime) -> None:
        """Start the wall time at `start`.

        Args:
            start: The wall time to start at.
        """
        self._offset = start - super().wall()

    @override
    def wall(self) -> datetime:
        return super().wall() + self._offset


class Pathed(FixtureAdapter):
    """`plan` sends each planned request to its path in a canary's directory."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        plan = await super().plan(context, source, pin)
        root = f"{FIXTURE_HOST}/"
        requests = tuple(
            dataclasses.replace(
                request, url=request.url.replace(root, f"{root}{CANARY}/", 1)
            )
            for request in plan.requests
        )
        return Plan(requests=requests, missing=plan.missing)


def _content(world: World) -> str:
    # The text of the lock's `content`, as the output file holds it.
    return json.dumps(json.loads(world.output.read_bytes())["content"])


async def test_content_holds_no_canary_of_the_run_s_time_home_or_urls(
    tmp_path: Path,
) -> None:
    """A run with canaries locks the content, and the ID, of a run with none."""
    plain = World(tmp_path / "plain")
    await plain.lock()
    data = tmp_path / "data"
    shutil.copytree(FIXTURE_DATA, data)
    shutil.copytree(FIXTURE_DATA, data / CANARY)
    marked = World(
        tmp_path / f"home-{CANARY}",
        local={FIXTURE_ORIGIN: FixtureServer(data)},
        built_ins=built_in(Pathed),
        clock=Shifted(CANARY_TIME),
    )
    await marked.lock()
    lock = marked.read()
    assert lock.content == plain.read().content
    assert lock.snapshot_id == plain.read().snapshot_id
    for canary in (CANARY, "2061", str(marked.base)):
        assert canary not in _content(marked)
    # Each canary reached the run: its time is the lock's, its URLs are the
    # manifest's, and its home is the run's.
    assert lock.context.created_at.startswith("2061-08-17T")
    assert f"{FIXTURE_HOST}/{CANARY}/notes.json" in _manifest(marked)
    assert CANARY in str(marked.parts().home)


def _manifest(world: World) -> str:
    # The text of the retrieval manifest of the last run's snapshot.
    lock = world.read()
    named = lock.context.retrieval_manifest
    assert named is not None
    directory = world.store / "snapshots" / lock.snapshot_id.removeprefix("sha256:")
    return (directory / named.name).read_text(encoding="utf-8")


async def test_a_record_set_with_no_rows_is_locked_and_verifies(
    tmp_path: Path,
) -> None:
    """An ID file naming one absent ID: `records` 0 and no licenses, for each set."""
    world = World(tmp_path)
    await world.lock(world.recipe(ids="z999\n"))
    lock = world.read()
    assert [(entry.name, entry.records) for entry in lock.content.record_sets] == [
        ("fixture.items", 0),
        ("fixture.notes", 0),
    ]
    assert [
        (licensed.name, dict(licensed.licenses))
        for licensed in lock.licensing.record_sets
    ] == [("fixture.items", {}), ("fixture.notes", {})]
    report = await one_of(lambda: verify_run(world.output, environ=world.environ))
    assert report.ok


# Licensing: the shipped registry.


async def test_every_record_set_s_license_counts_agree_with_its_table(
    tmp_path: Path,
) -> None:
    """The counts sum to `records`, the table's rows, and its `_license` counts."""
    world = World(tmp_path)
    await world.lock()
    lock = world.read()
    entries = zip(lock.content.record_sets, lock.licensing.record_sets, strict=True)
    for entry, licensed in entries:
        digest = record_set_digest(
            entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
        )
        table = _read_table(world.store / table_path(digest))
        counts = dict(licensed.licenses)
        assert counts == {"CC0-1.0": entry.records}
        assert sum(counts.values()) == entry.records == table.num_rows
        assert Counter(table.column("_license").to_pylist()) == counts


def _read_table(path: Path) -> pa.Table:
    # The table store's one read mode.
    parquet = pq.ParquetFile(path, pre_buffer=False, page_checksum_verification=True)
    return pa.Table.from_batches(
        parquet.iter_batches(use_threads=False), schema=parquet.schema_arrow
    )


RCSB_RECORD_SETS = (
    "rcsb.entries",
    "rcsb.files",
    "rcsb.ligands",
    "rcsb.polymer_entities",
)


@pytest.mark.parametrize("record_set", RCSB_RECORD_SETS)
def test_each_rcsb_record_set_is_tagged_cc0_by_the_shipped_registry(
    record_set: str,
) -> None:
    """A table of the record set, built here, gets `CC0-1.0` on every record."""
    registry = FIXTURE_DATA.parent.parent.parent / "licenses" / "registry.toml"
    tagger = LicenseTagger(registry.read_bytes())
    batch = pa.RecordBatch.from_pylist(
        [{"_id": f"{record_set}:{number}"} for number in range(3)]
    )
    tagged = tagger.tag(record_set, batch)
    assert tagged.column("_license").to_pylist() == ["CC0-1.0"] * 3
    assert dict(tagger.counts(record_set)) == {"CC0-1.0": 3}
    assert tagger.verdict().verdict.value == "ok"


# Plugins (ADR 0031).


async def test_a_plugin_s_records_are_unverified(tmp_path: Path, site: Site) -> None:
    """No rule of the shipped registry covers a plugin's record set."""
    site.plugin()
    world = demo_world(tmp_path)
    result = await world.lock(world.recipe(DEMO_RECIPE))
    lock = world.read()
    (licensed,) = lock.licensing.record_sets
    assert (licensed.name, dict(licensed.licenses)) == ("demo.items", {UNVERIFIED: 2})
    assert result.verdict == lock.licensing.verdict.verdict.value
    assert "unverified" in result.reason_codes


async def test_the_lock_names_a_plugin_s_distribution(
    tmp_path: Path, site: Site
) -> None:
    """`context.adapters` records the distribution and version of each adapter."""
    site.plugin(distribution="demo-plugin", version="1.5")
    world = demo_world(tmp_path)
    await world.lock(world.recipe(BOTH_RECIPE))
    adapters = [
        (adapter.id, adapter.distribution, adapter.version)
        for adapter in world.read().context.adapters
    ]
    assert adapters[0] == ("demo", "demo-plugin", "1.5")
    assert adapters[1][:2] == ("fixture", "provsnap")


async def test_a_plugin_that_reaches_an_undeclared_host_fails(
    tmp_path: Path, site: Site
) -> None:
    """Its context refuses the URL before anything is sent."""
    site.plugin(
        "class Adapter(Demo):\n"
        "    async def plan(self, context, source, pin):\n"
        "        await context.read_api('https://elsewhere.example.org/x.json')\n"
    )
    world = demo_world(tmp_path)
    with raises_exactly(
        UrlNotAllowedError,
        'the URL "https://elsewhere.example.org/x.json" is not allowed: its origin'
        " is not one that this client may reach",
    ):
        await world.lock(world.recipe(DEMO_RECIPE))
    assert not world.output.exists()


async def test_an_adapter_s_context_refuses_another_adapter_s_host(
    tmp_path: Path, site: Site
) -> None:
    """A plugin's context is bound to its own hosts, not the fixture's."""
    site.plugin(
        "class Adapter(Demo):\n"
        "    async def plan(self, context, source, pin):\n"
        f"        await context.read_api({FIXTURE_HOST + '/releases.json'!r})\n"
    )
    world = demo_world(tmp_path)
    with raises_exactly(
        UrlNotAllowedError,
        f'the URL "{FIXTURE_HOST}/releases.json" is not allowed: its origin is not'
        " one that this client may reach",
    ):
        await world.lock(world.recipe(BOTH_RECIPE))
    assert "/releases.json" not in world.sent()[len(PLANNING_TARGETS) :]


async def test_a_redirect_to_another_adapter_s_host_is_refused(
    tmp_path: Path, site: Site
) -> None:
    """The client follows a redirect only within the calling adapter's hosts."""
    site.plugin()
    world = demo_world(tmp_path, items_json=f"{FIXTURE_HOST}/notes.json")
    with raises_exactly(
        RedirectRefusedError,
        f'the redirect to "{FIXTURE_HOST}/notes.json" is refused: its origin is not'
        " one that this client may reach",
    ):
        await world.lock(world.recipe(DEMO_RECIPE))


async def test_a_lock_naming_an_uninstalled_plugin_s_source_verifies(
    tmp_path: Path, site: Site
) -> None:
    """`verify` imports no adapter, so the plugin may be gone (ADR 0088)."""
    module = site.plugin()
    world = demo_world(tmp_path)
    await world.lock(world.recipe(DEMO_RECIPE))
    for path in site.path.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    del sys.modules[module]
    report = await one_of(lambda: verify_run(world.output, environ=world.environ))
    assert report.ok
    assert module not in sys.modules


# Batches: each is checked before it reaches a table (ADR 0084).


@pytest.mark.parametrize("plugin", [True, False], ids=["plugin", "built-in"])
async def test_a_batch_with_a_string_that_is_not_utf_8_is_refused(
    tmp_path: Path, site: Site, *, plugin: bool
) -> None:
    """Arrow's full validation refuses it as the adapter's defect, before any table."""
    if plugin:
        site.plugin(
            "import pyarrow as pa\n"
            "class Adapter(Demo):\n"
            "    def batch(self, items):\n"
            "        batch = super().batch(items)\n"
            "        index = batch.schema.get_field_index('item')\n"
            "        bad = pa.array([b'\\xff'] * batch.num_rows, type=pa.binary())\n"
            "        return batch.set_column(\n"
            "            index, batch.schema.field(index), bad.view(pa.string())\n"
            "        )\n"
        )
        world = demo_world(tmp_path)
        recipe = world.recipe(DEMO_RECIPE)
        error, source, name = PluginInvalidError, "demo", "demo.items"
    else:
        world = World(tmp_path, built_ins=built_in(NotUtf8))
        recipe = world.recipe()
        error, source, name = InternalError, "fixture", "fixture.items"
    with raises_exactly(
        error,
        f"the adapter of {source} yields a batch of {name} that fails Arrow's full"
        " validation, as a string that is not UTF-8 does",
    ):
        await world.lock(recipe)
    assert world.tables() == []
    assert not world.output.exists()


def _replaced(
    batch: pa.RecordBatch, column: str, values: list[object]
) -> pa.RecordBatch:
    index = batch.schema.get_field_index(column)
    field_ = batch.schema.field(index)
    return batch.set_column(index, field_, pa.array(values, type=field_.type))


class Unprefixed(Rewriting):
    """Each item's `_id` has the notes' prefix."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        ids = [f"fixture.note:{value}" for value in batch.column("fixture_id")]
        return name, _replaced(batch, "_id", untyped(ids))


class Spaced(Rewriting):
    """Each record's `_id` holds a space, which the `_id` grammar refuses."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        return name, _replaced(batch, "_id", ["fixture.item:a b"] * batch.num_rows)


class Undeclared(Rewriting):
    """Each batch is yielded for a record set that the adapter does not declare."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        return "fixture.others", batch


class Narrowed(Rewriting):
    """Each batch lacks its last column."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        return name, batch.drop_columns([batch.schema.names[-1]])


class Unpaired(Rewriting):
    """Each batch is yielded alone, not in a pair with its name."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        return batch


async def _releases_alone(
    self: FixtureAdapter, context: AdapterContext, source: NormalizedSource
) -> object:
    resolution = await FixtureAdapter.resolve(self, context, source)
    return resolution.releases


async def _requests_alone(
    self: FixtureAdapter, context: AdapterContext, source: NormalizedSource, pin: Pin
) -> object:
    plan = await FixtureAdapter.plan(self, context, source, pin)
    return plan.requests


# Built here, since a method that returns the wrong type is no override that
# the type checker accepts.
BadResolution = type("BadResolution", (FixtureAdapter,), {"resolve": _releases_alone})
"""The fixture, whose `resolve` returns the releases alone."""

BadPlan = type("BadPlan", (FixtureAdapter,), {"plan": _requests_alone})
"""The fixture, whose `plan` returns the requests alone."""


def _nothing_fetched(*_: object) -> object:
    # A plain function in place of the coroutine method `fetch`.
    return ()


SyncFetch = type("SyncFetch", (FixtureAdapter,), {"fetch": _nothing_fetched})
"""The fixture, whose `fetch` is a plain function."""


class ShortFetch(FixtureAdapter):
    """`fetch` returns no artifact for the plan's last request."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        return (await super().fetch(context, plan))[:-1]


class Twice(FixtureAdapter):
    """`plan` requests the notes twice."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        plan = await super().plan(context, source, pin)
        return Plan(requests=(*plan.requests, plan.requests[-1]), missing=plan.missing)


class Lowered(FixtureAdapter):
    """The fixture, with a ceiling of 3 requests to its host."""

    ceilings = Ceilings(
        max_requests={FIXTURE_HOST: 3}, max_bytes=FixtureAdapter.ceilings.max_bytes
    )


@pytest.mark.parametrize(
    ("adapter", "message"),
    [
        (
            BadResolution,
            "the adapter of fixture resolves to something other than a Resolution",
        ),
        (BadPlan, "the adapter of fixture plans something other than a Plan"),
        (
            SyncFetch,
            (
                "the adapter of fixture has a fetch that returns something that"
                " cannot be awaited"
            ),
        ),
        (
            ShortFetch,
            (
                "the fetch of fixture does not return one artifact that its context"
                " read for each planned request, in plan order"
            ),
        ),
        (
            Unpaired,
            (
                "the adapter of fixture yields something other than a pair of a"
                " record-set name and a record batch"
            ),
        ),
        (
            Undeclared,
            (
                "the adapter of fixture yields a batch of a record set that it does not"
                " declare or the selection does not request"
            ),
        ),
        (
            Narrowed,
            (
                "the adapter of fixture yields a batch of fixture.items that does not"
                " have the declared schema"
            ),
        ),
        (
            Unprefixed,
            (
                "the adapter of fixture yields a record of fixture.items whose _id"
                " lacks the declared prefix"
            ),
        ),
    ],
)
async def test_a_built_in_adapter_that_breaks_the_protocol_is_a_defect(
    tmp_path: Path, adapter: type, message: str
) -> None:
    """Exit 1, and neither a table nor the output is written."""
    world = World(tmp_path, built_ins=built_in(adapter))
    with raises_exactly(InternalError, message):
        await world.lock()
    assert world.tables() == []
    assert not world.output.exists()


class CaseTwins(FixtureAdapter):
    """`plan` adds a request whose artifact differs from the first's in case alone."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        plan = await super().plan(context, source, pin)
        first = plan.requests[0]
        assert first.artifact is not None
        twin = dataclasses.replace(
            first, url=f"{first.url}?twin", artifact=first.artifact.upper()
        )
        return Plan(requests=(*plan.requests, twin), missing=plan.missing)


class Refusing(Rewriting):
    """Each pair meets the refusal that a core type gives a plugin's value."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        msg = f"a core type refuses a batch of {name}"
        raise PluginInvalidError(msg)


@pytest.mark.parametrize("adapter", [CaseTwins, Refusing], ids=["plan", "normalize"])
async def test_a_core_type_s_refusal_of_a_built_in_adapter_is_a_defect(
    tmp_path: Path, adapter: type
) -> None:
    """A plugin's break is exit 2; the same break by a built-in adapter is exit 1."""
    world = World(tmp_path, built_ins=built_in(adapter))
    with raises_exactly(
        InternalError,
        "the built-in adapter fixture breaks a rule of the adapter protocol",
    ):
        await world.lock()
    assert not world.output.exists()


UNAWAITABLE = (
    "the adapter of demo has a {} that returns something that cannot be awaited"
)
"""The message of a plugin method, `resolve`, `plan`, or `fetch`, of the wrong kind."""

NOT_ITERATOR = (
    "the adapter of demo has a normalize that returns something other than an async"
    " iterator"
)
"""The message of a plugin's `normalize` of the wrong kind."""


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "    def resolve(self, context, source):\n        return None\n",
            UNAWAITABLE.format("resolve"),
        ),
        (
            "    def plan(self, context, source, pin):\n        return None\n",
            UNAWAITABLE.format("plan"),
        ),
        (
            "    def fetch(self, context, plan):\n        return ()\n",
            UNAWAITABLE.format("fetch"),
        ),
        (
            (
                "    async def normalize(self, context, source, retrieved):\n"
                "        return []\n"
            ),
            NOT_ITERATOR,
        ),
        (
            (
                "    def normalize(self, context, source, retrieved):\n"
                "        yield from ()\n"
            ),
            NOT_ITERATOR,
        ),
    ],
    ids=["resolve", "plan", "fetch", "coroutine-normalize", "sync-normalize"],
)
async def test_a_plugin_method_of_the_wrong_kind_is_the_plugin_s_defect(
    tmp_path: Path, site: Site, body: str, message: str
) -> None:
    """Found where the engine calls it: `plugin.invalid`, not a `TypeError`."""
    site.plugin(f"class Adapter(Demo):\n{body}")
    world = demo_world(tmp_path)
    with raises_exactly(PluginInvalidError, message):
        await world.lock(world.recipe(DEMO_RECIPE))
    assert not world.output.exists()


async def test_a_record_that_breaks_a_rule_is_an_upstream_error(
    tmp_path: Path,
) -> None:
    """Its message names the rule's code and the record set, never the value."""
    world = World(tmp_path, built_ins=built_in(Spaced))
    with raises_exiting(
        InvalidRecordIdError,
        "a record that the adapter of fixture yields for fixture.items breaks a rule"
        " of the lock specification: record.invalid_id",
        6,
    ):
        await world.lock()


class Duplicated(Rewriting):
    """Every item's `_id` is the first item's."""

    @override
    def rewrite(self, name: str, batch: pa.RecordBatch) -> object:
        if name != "fixture.items":
            return name, batch
        first = batch.column("_id")[0].as_py()
        return name, _replaced(batch, "_id", [first] * batch.num_rows)


async def test_a_duplicate_id_from_an_adapter_is_an_upstream_error(
    tmp_path: Path,
) -> None:
    """The table's writer refuses it, and the run gives it the upstream origin."""
    world = World(tmp_path, built_ins=built_in(Duplicated))
    with raises_exiting(
        DuplicateRecordIdError,
        "the table of fixture.items has two records with one _id, in rows 1 and 2",
        6,
    ):
        await world.lock()
    assert not world.output.exists()


# Free space (ADR 0076).


async def test_a_run_short_of_disk_stops_at_the_preflight_before_any_planned_request(
    tmp_path: Path,
) -> None:
    """The planning reads fit, the plan's file does not: exit 7, nothing more sent."""
    world = World(tmp_path)
    # The items file declares 217 bytes, and 464 once unpacked.
    disk = ScriptedDisk(SystemDisk(), free_space=400)
    with raises_exactly(
        NoSpaceError,
        "the store's tmp has 400 bytes free, fewer than the 681 bytes needed",
    ):
        await world.lock(run_options=RunOptions(disk=disk))
    assert world.sent() == PLANNING_TARGETS
    assert not world.output.exists()


# Ceilings (ADR 0062).


async def test_a_lowered_ceiling_refuses_the_plans_before_any_planned_request(
    tmp_path: Path,
) -> None:
    """Exit 2, and the journal holds the planning reads alone."""
    world = World(tmp_path)
    with raises_exactly(
        PlanOverCeilingError,
        "the plans exceed their ceilings: https://fixtures.provsnap.invalid would"
        " get 4 requests, 2 planned and 2 sent while planning, over its ceiling"
        " of 3",
    ):
        await world.lock(max_requests={FIXTURE_HOST: 3})
    assert world.sent() == PLANNING_TARGETS
    assert not world.output.exists()


async def test_the_flag_raises_an_adapter_s_own_ceiling(tmp_path: Path) -> None:
    """An adapter's ceiling of 3 refuses the plans; a flag of 4 lets them run."""
    world = World(tmp_path, built_ins=built_in(Lowered))
    with raises_exactly(
        PlanOverCeilingError,
        "the plans exceed their ceilings: https://fixtures.provsnap.invalid would"
        " get 4 requests, 2 planned and 2 sent while planning, over its ceiling"
        " of 3",
    ):
        await world.lock()
    result = await world.lock(max_requests={FIXTURE_HOST: 4})
    assert result.snapshot_id == world.read().snapshot_id


async def test_a_plan_with_one_url_twice_is_refused_before_any_planned_request(
    tmp_path: Path,
) -> None:
    """The planner refuses it as the adapter's defect."""
    world = World(tmp_path, built_ins=built_in(Twice))
    with raises_exactly(
        InternalError, "the plan of fixture requests one URL twice: requests 1 and 2"
    ):
        await world.lock()
    assert world.sent() == PLANNING_TARGETS


async def test_the_client_refuses_the_request_past_its_ceiling(
    tmp_path: Path,
) -> None:
    """A ceiling below the planning reads is met by the client: exit 6."""
    world = World(tmp_path)
    with raises_exactly(
        CeilingExceededError,
        f'the request to "{FIXTURE_HOST}/index-2026.1.json" was not sent: it would'
        f" pass the ceiling of 1 requests to {FIXTURE_HOST}",
    ):
        await world.lock(max_requests={FIXTURE_HOST: 1})
    assert world.sent() == PLANNING_TARGETS[:1]


async def test_a_byte_ceiling_below_the_plan_s_files_refuses_the_plans(
    tmp_path: Path,
) -> None:
    """The fixture's items file declares more bytes than the run's ceiling."""
    world = World(tmp_path)
    with raises_exactly(
        PlanOverCeilingError,
        "the plans exceed their ceilings: the plan of fixture declares 217 bytes of"
        " files, over its ceiling of 10",
    ):
        await world.lock(max_bytes=10)
    assert world.sent() == PLANNING_TARGETS


@pytest.mark.parametrize("ceiling", [-1, 2**63])
async def test_a_byte_ceiling_out_of_range_is_refused_before_the_store(
    tmp_path: Path, ceiling: int
) -> None:
    """A usage error, before any store is made."""
    world = World(tmp_path)
    with raises_exactly(
        UsageError, "a byte ceiling is an integer from 0 to 9007199254740991"
    ):
        await world.lock(max_bytes=ceiling)
    assert not world.store.exists()


WINDOW = OffHours(
    weekends=True, starts=time(21), ends=time(5), time_zone="America/New_York"
)
"""An off-hours window, which a group with a large-run note states."""

NOTE = "Run on weekends, or from 9 pm to 5 am."


def _noted(threshold: int) -> PolicyTable:
    # The fixture's host in a group of its own, whose note comes past the
    # threshold.
    group = GroupPolicy(
        name="fixture",
        hosts=(Host(host=FIXTURE_ORIGIN.host, kind=HostKind.API),),
        rate=FAST.default.rate,
        connections=FAST.default.connections,
        large_run_note=NOTE,
        off_hours=WINDOW,
        numbers=Numbers(large_run_threshold=threshold),
    )
    return PolicyTable(groups=(group,), default=FAST.default)


async def test_a_large_run_note_is_handed_on_once(tmp_path: Path) -> None:
    """Two planned requests pass a threshold of 1: the note comes once."""
    world = World(tmp_path, policies=_noted(1))
    handed: list[str] = []
    result = await world.lock(notices=handed)
    assert result.notices == (NOTE,)
    assert handed == [NOTE]


async def test_no_note_comes_at_the_threshold(tmp_path: Path) -> None:
    """Two planned requests do not pass a threshold of 2."""
    world = World(tmp_path, policies=_noted(2))
    assert (await world.lock()).notices == ()


# Responses.


async def test_a_deeply_nested_fixture_response_is_an_upstream_error(
    tmp_path: Path,
) -> None:
    """The release listing nests past the parser's bound: exit 6."""
    data = tmp_path / "data"
    shutil.copytree(FIXTURE_DATA, data)
    (data / "releases.json").write_text("[" * 40 + "]" * 40, encoding="utf-8")
    world = World(tmp_path, local={FIXTURE_ORIGIN: FixtureServer(data)})
    with raises_exiting(
        NestingTooDeepError, "the JSON text nests more than 32 deep", 6
    ):
        await world.lock()


# Healing (ADR 0072).


def _pinned_raw(world: World) -> str:
    # The `raw_sha256` of the items file, as the snapshot's manifest lists it.
    lock = world.read()
    manifest = lock.context.retrieval_manifest
    assert manifest is not None
    directory = world.store / "snapshots" / lock.snapshot_id.removeprefix("sha256:")
    for line in (directory / manifest.name).read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["kind"] == "pinned":
            return str(row["raw_sha256"])
    pytest.fail("the manifest lists no pinned artifact")


async def test_a_damaged_blob_fails_one_lock_and_the_next_heals_it(
    tmp_path: Path,
) -> None:
    """The second run exits 4 naming the blob; the third downloads it again."""
    world = World(tmp_path)
    first = await world.lock()
    raw = _pinned_raw(world)
    flip(world.store / blob_path(raw))
    damaged = _digest(world.store / blob_path(raw))
    with raises_exactly(
        BlobMismatchError,
        f"the blob {raw} does not hash to its name: its bytes hash to {damaged}",
    ):
        await world.lock()
    third = await world.lock()
    assert third.snapshot_id == first.snapshot_id
    assert [(blob.url, blob.raw_sha256) for blob in third.healed] == [(ITEMS_URL, raw)]
    assert _digest(world.store / blob_path(raw)) == raw


def _digest(path: Path) -> str:
    # The digest of a file's bytes, as the store names a blob.
    return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
