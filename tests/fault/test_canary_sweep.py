# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The canary sweep: no secret of a run reaches anything that provsnap writes.

A canary, a secret shaped like an API key, sits in four places. It is in a
credential bound to one origin, in the user-info of the proxy that the
environment names, and in the query of the target that a redirect names. It
is also in what the server sends on failure: error pages, and answers that
break the HTTP protocol around it (ADR 0065). A run through the real
transport and the polite client then meets retries, a hop to another origin,
failures, two downloads that fail, and an interrupt, at the fault server,
with every logger at DEBUG, the HTTP libraries' own included. The downloads
fetch files whose queries hold the canary: one is not there, and the body of
another always breaks off, so its restarts run out. The third is served
whole with a strong ETag and stored, and then fetched again, which the
server answers 304, so the store revalidates it. The interrupt is a
cancellation of the work while a body trickles in, as the bridge cancels the
work on Ctrl-C (ADR 0009). One malformed answer is also asked for through
the transport alone, since the client hands its callers copies of the
transport's errors.

The run is composed as the engine will compose it, in a store of the test's
own. The client's sink writes each event to the run's journal file as well
as to a list, and each download writes into the store's partial file, whose
head the catalog keeps (ADR 0079, ADR 0075). The stored file gives the
catalog a blob's row, its encoding, and the row that revalidates it
(ADR 0077).

Then the sweep reads every event, every typed error's text and attributes,
every formatted traceback with its chain, each download's partial rows as
the catalog gives them, the stored file's rows, and every log record. It
reads every file under the store's root but `blobs/` twice. While the run is
open it reads the catalog with its `-wal` and `-shm` files, which hold the
rows that the run wrote, the journal so far, and the partial files in
`tmp/`. The broken body is cut before the canary that it echoes, so its
partial holds no canary that the server sent. Once the run has closed, it
reads every file again, the whole journal among them, and the journal's
lines once more with their JSON escapes undone. It looks in each text, and
in each text with its percent-encodings undone, for the canary as it is,
percent-encoded, and in base64 at each of the three alignments that a longer
encoded text can give it. So it fails if the `httpx2` request line is not
redacted, or if an event, an error, a journal line, a catalog row, or a
temporary file holds a query unredacted. It fails if an encoder writes the
canary, whichever of its characters the encoder leaves as they are. It also
fails if a typed error chains a library exception, whose text echoes a
malformed answer. The sweep runs before any other check, and each failure's
class and whole message are checked after it, as is the journal against the
list of events.

Two more checks fail on a logger that the filter on the libraries' loggers
misses (ADR 0065). First, no record of `httpcore2` or of a logger under it
may be kept, since the run is nothing but provsnap's own exchanges, whose
DEBUG records the filter drops. That fails on a missed `connection`,
`http11`, or `proxy`, which log in this run, whatever their records say.
Second, while the transport is open, the one filter that it attached must be
on `httpx2` and on every logger that exists under `httpcore2`. The run first
makes each of those as the libraries' own modules would. That fails on any
logger missed, the bare `httpcore2`, `http2`, and `socks` among them, which
no run of HTTP/1.1 without a SOCKS proxy writes to.

The test also checks that the canary was in play: the proxy received it in
its credentials, the first origin in its header, and the second origin in
its query, which the credential did not follow (ADR 0065).
"""

import base64
import json
import logging
import os
import random
import subprocess
import sys
import traceback
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import override
from urllib.parse import quote, quote_plus, unquote, unquote_plus

import anyio
import pytest
from exact_errors import raises_exactly

from fakes.clock import FakeClock
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fault.harness import HANG_GUARD, Steady, origins_of, run_scenario
from fault.scenarios import (
    LOCALHOST,
    Drop,
    End,
    File,
    Origin,
    OriginUrl,
    Proxy,
    Raw,
    Reply,
    Route,
    Scenario,
    Step,
    Trickle,
    redirect,
    strong_etag,
)
from fault.server import (
    TESTS_ROOT,
    Arrival,
    Certificates,
    FaultServer,
    environment_with_paths,
)
from provsnap._core.canonical import digest
from provsnap._core.errors import ProvsnapError, UpstreamError
from provsnap._net.client import PoliteClient
from provsnap._net.download import download, url_sha256
from provsnap._net.errors import (
    ProtocolError,
    RedirectRefusedError,
    ResumeFailedError,
    RetriesExhaustedError,
)
from provsnap._net.events import (
    EVENTS,
    ClosedEvent,
    EventSink,
    NetEvent,
    OpenedEvent,
    ProxyInUse,
)
from provsnap._net.limiter import Politeness
from provsnap._net.policy import DEFAULT, GroupPolicy, Host, HostKind, PolicyTable
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import MARK, UrlOrigin, parse_url
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    Credential,
    Method,
    NotModified,
    PartialRow,
    Promoted,
    Request,
    ResponseClass,
    RevalidationRow,
    Transport,
)
from provsnap._store.disk import Access
from provsnap._store.journal import JournalHeader
from provsnap._store.layout import (
    BLOBS,
    CATALOG,
    HOME_VARIABLE,
    SIDE_SUFFIXES,
    TMP,
    journal_path,
)
from provsnap._store.store import RunStore, open_run

pytestmark = pytest.mark.anyio

CANARY = "canary7Hq2+Zs9/Xc4=Wm"
"""The secret, with characters that percent-encoding and base64 both change."""

PROXY_USER = "sweeper"
"""The user of the proxy's credentials, whose password is the canary."""

KEY_HEADER = "X-Api-Key"
"""The header that carries the credential."""

GROUP = "sweep"
"""The limit group of the bound origins."""

MAIN = "main"
OTHER = "other"
UNBOUND = "unbound"
RELAY = "relay"
"""The scenario's origins, the last of which the client is not bound to, and
its proxy."""

PAGE = (
    "<!DOCTYPE html>\n<html><body><h1>Error</h1>\n"
    f"<p>Your key {CANARY} was refused.</p></body></html>\n"
).encode()
"""An error page that echoes the canary, as a careless server might."""

GARBLED = b"HTTP/1.1 200 OK\r\nX-Echo " + CANARY.encode() + b"\r\n\r\n"
"""A response head whose last line has no colon and holds the canary."""

CHUNKED = (
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + CANARY.encode() + b"\r\n"
)
"""A response whose head is whole and whose first chunk line is the canary."""

NEXT = f"/next?token={CANARY}"
"""The target of the redirect, whose query holds the canary."""

BROKEN_FILE = f"/file?token={CANARY}"
"""A file whose query holds the canary, and whose bodies all break off."""

GONE_FILE = f"/gone?token={CANARY}"
"""A file whose query holds the canary, and which is not there."""

KEPT_FILE = f"/kept?token={CANARY}"
KEPT = b"the bytes of the kept file"
KEPT_ETAG = strong_etag("kept")
"""A file whose query holds the canary, its bytes, and its strong ETag: it is
served whole and stored, and then revalidated with a 304."""

RESTARTS = DEFAULT.numbers.max_restarts
"""How many times one download may start its file over."""

DEADLINE = 120.0
"""The deadline that the request of each download states, since no policy
gives a download one."""

NAMES_SEED = 20261203
"""The seed of the source that draws the store's run ID and temporary names."""

SERVED_BYTES = BLOBS.parts[0]
"""The store's directory whose files hold the bytes of files as they were
served, which the sweep leaves out."""

LIBRARY_LOGGERS = (
    "httpx2",
    "httpcore2",
    "httpcore2.connection",
    "httpcore2.http11",
    "httpcore2.http2",
    "httpcore2.proxy",
    "httpcore2.socks",
)
"""The loggers that the filter must be on: `httpx2`, and `httpcore2` with the
five children it logs on in both supported versions."""


def forms(secret: str) -> frozenset[str]:
    """Return every form in which a secret is searched for.

    Args:
        secret: The secret.

    Returns:
        The secret as it is; percent-encoded, with upper and lowercase digits,
        and form-encoded; and the part of its base64 that every alignment in
        a longer text keeps, in the standard and the URL-safe alphabets.
    """
    raw = secret.encode()
    encoded = quote(secret, safe="")
    found = {secret, encoded, quote_plus(secret)}
    found.add(
        "".join(
            part.lower() if part.startswith("%") else part for part in _escapes(encoded)
        )
    )
    for offset in range(3):
        # Bytes before the secret shift where its groups of three begin, so
        # only the characters that its own bytes alone decide are kept.
        text = base64.b64encode(bytes(offset) + raw).decode("ascii")
        kept = text[-(-offset // 3) * 4 : (offset + len(raw)) // 3 * 4]
        found.add(kept)
        found.add(kept.replace("+", "-").replace("/", "_"))
    return frozenset(found)


def unquoted(text: str) -> tuple[str, str, str]:
    """Return a text as it is and with its percent-encodings undone, both ways.

    An encoder may leave any of the canary's characters as they are, as
    `urllib.parse.quote` leaves `/`, so no list of encoded forms holds every
    one; undone, each holds the canary as it is.

    Args:
        text: The text.

    Returns:
        The text, the text after `unquote`, and the text after `unquote_plus`.
    """
    return text, unquote(text), unquote_plus(text)


def tee(*sinks: EventSink) -> EventSink:
    """Return a sink that hands each event to every sink given, in order.

    Args:
        *sinks: The sinks.

    Returns:
        The sink.
    """

    def sink(event: NetEvent) -> None:
        for each in sinks:
            each(event)

    return sink


def store_files(location: Path, *, leave_out: Collection[str]) -> dict[str, bytes]:
    """Read every regular file under a store's root, without following a link.

    Args:
        location: The store's root.
        leave_out: The names of the directories at the root whose files are
            not read.

    Returns:
        Each file's bytes, by its path below the root.
    """
    found: dict[str, bytes] = {}
    for directory, directories, names in location.walk():
        if directory == location:
            directories[:] = [name for name in directories if name not in leave_out]
        for name in names:
            path = directory / name
            if path.is_file() and not path.is_symlink():
                found[path.relative_to(location).as_posix()] = path.read_bytes()
    return found


def journal_text(journal: bytes) -> str:
    """Return a journal's lines with their JSON escapes undone.

    An encoder may escape any character of a string, as JSON allows a
    backslash before `/`. So a line can hold the canary in a form that no
    list of encoded forms holds; decoded and written again without escapes,
    it holds the canary as it is.

    Args:
        journal: The journal's bytes.

    Returns:
        Each line, decoded and dumped again with no escape that it can do
        without.
    """
    return "\n".join(
        json.dumps(json.loads(line), ensure_ascii=False)
        for line in journal.splitlines()
    )


def library_loggers() -> dict[str, logging.Logger]:
    """Return the loggers of the HTTP libraries that exist now, by name.

    Returns:
        `httpx2`, and `httpcore2` and every logger under it, where each is a
        logger and not only the placeholder of a child's parent.
    """
    return {
        name: logger
        for name, logger in logging.Logger.manager.loggerDict.items()
        if isinstance(logger, logging.Logger) and _of_library(name)
    }


def filters_before_opening() -> dict[str, list[object]]:
    """Make the libraries' loggers that a run may not make, and note their filters.

    Each is made as the library's own module would make it on import, so
    that a filter attached when a transport opens must be on it too.

    Returns:
        The filters of each logger of the libraries, by its name.
    """
    for name in LIBRARY_LOGGERS:
        logging.getLogger(name)
    return {name: list(logger.filters) for name, logger in library_loggers().items()}


def filters_gained(before: dict[str, list[object]]) -> dict[str, tuple[object, ...]]:
    """Return the filters that each logger of the libraries has gained.

    Args:
        before: The filters of each logger, by name, as they stood before.

    Returns:
        The filters that each logger holds now and did not hold before, by
        its name.
    """
    return {
        name: tuple(
            found for found in logger.filters if found not in before.get(name, [])
        )
        for name, logger in library_loggers().items()
    }


def _of_library(name: str) -> bool:
    return name in {"httpx2", "httpcore2"} or name.startswith("httpcore2.")


def _escapes(text: str) -> Iterator[str]:
    index = 0
    while index < len(text):
        step = 3 if text[index] == "%" else 1
        yield text[index : index + step]
        index += step


class Records(logging.Handler):
    """A handler that keeps every record it is handed, formatted whole."""

    def __init__(self) -> None:
        """Keep nothing yet, at every level."""
        super().__init__(logging.DEBUG)
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        self.kept: list[tuple[str, str]] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Keep one record, with its logger's name.

        Args:
            record: The record.
        """
        self.kept.append((record.name, self.format(record)))


@pytest.fixture
def every_record() -> Iterator[Records]:
    """Set every logger to DEBUG and keep every record, for the test's length.

    The loggers that exist now are set one by one, the libraries' among
    them, so that a level of their own cannot hide a record; any made later
    takes the root's.

    Yields:
        The handler that keeps the records.
    """
    root = logging.getLogger()
    loggers = [
        logger
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    levels = {logger: logger.level for logger in (root, *loggers)}
    handler = Records()
    for logger in levels:
        logger.setLevel(logging.DEBUG)
    root.addHandler(handler)
    # A logger that does not pass its records on gets the handler itself.
    closed = [logger for logger in loggers if not logger.propagate]
    for logger in closed:
        logger.addHandler(handler)
    try:
        yield handler
    finally:
        for logger in closed:
            logger.removeHandler(handler)
        root.removeHandler(handler)
        for logger, level in levels.items():
            logger.setLevel(level)


def _scenario() -> Scenario:
    def route(origin: str, target: str, *steps: Step) -> Route:
        return Route(origin, "GET", target, steps, repeat=False)

    cut = Reply(200, body=PAGE, send=len(PAGE) // 2, end=End.CLOSE)
    broken = File(PAGE, etag=strong_etag("swept"), send=len(PAGE) // 2, end=End.CLOSE)
    return Scenario(
        origins=(Origin(MAIN), Origin(OTHER), Origin(UNBOUND)),
        proxies=(Proxy(RELAY, credentials=(PROXY_USER, CANARY)),),
        routes=(
            route(
                MAIN,
                "/retried",
                Drop(reset=True),
                Reply(500, body=PAGE),
                Reply(200, body=b"retried"),
            ),
            route(MAIN, "/start", redirect(302, OriginUrl(OTHER, NEXT))),
            route(OTHER, NEXT, Reply(200, body=b"arrived")),
            route(MAIN, "/broken", Reply(500, body=PAGE), Reply(500, body=PAGE)),
            route(MAIN, "/fine", Reply(200, body=b"fine")),
            route(MAIN, "/away", redirect(302, OriginUrl(UNBOUND, NEXT))),
            route(MAIN, "/garbled", Raw(GARBLED)),
            route(MAIN, "/chunked", Raw(CHUNKED)),
            route(MAIN, "/missing", Reply(404, body=PAGE)),
            route(MAIN, "/again", Reply(200, body=b"again")),
            route(MAIN, BROKEN_FILE, *(broken,) * (RESTARTS + 1)),
            route(MAIN, GONE_FILE, Reply(404, body=PAGE)),
            route(
                MAIN,
                KEPT_FILE,
                File(KEPT, etag=KEPT_ETAG),
                Reply(304, headers=(("ETag", KEPT_ETAG),)),
            ),
            route(MAIN, "/cut", cut),
            route(MAIN, "/trickle", Trickle(interval=0.01)),
            route(MAIN, "/direct", Raw(GARBLED)),
        ),
    )


@dataclass(frozen=True, slots=True)
class Failure:
    """A failure that the run meets, and the error it expects of it.

    Attributes:
        error: The class of the error.
        message: Its whole message.
        raised: What was raised, or `None` if nothing was.
    """

    error: type[ProvsnapError]
    message: str
    raised: ProvsnapError | None


@dataclass
class Sweep:
    """What a run leaves that the sweep reads.

    Attributes:
        failures: Each failure of the run, with the error it raised.
        interrupt: The cancellation that unwound the interrupted call.
        events: Every event of the client.
        bodies: The body of each response read whole, by target.
        partials: The catalog's rows of each download's partial files, read
            while the run was open, by target.
        revalidations: The catalog's revalidation row of each download, read
            while the run was open, by target.
        blobs: The catalog's row of each stored blob and the encodings it
            was served with, read while the run was open, by raw digest.
        stored: Each download that the store had to keep, by target, with
            what the store gave for it or the error that stopped it.
        attached: The filters that each logger of the HTTP libraries gained
            when the transport opened, as they stood while it was open, by
            the logger's name.
        files: The bytes of each file of the store but its blobs, by when
            it was read and its path below the store's root.
        run_id: The run's ID.
        journal: The bytes of the run's journal file, once the run closed.
        left: The names that the store's `tmp/` held once the run closed.
    """

    failures: list[Failure] = field(default_factory=list)
    interrupt: list[BaseException] = field(default_factory=list)
    events: tuple[NetEvent, ...] = ()
    bodies: dict[str, bytes] = field(default_factory=dict)
    partials: dict[str, tuple[PartialRow, ...]] = field(default_factory=dict)
    revalidations: dict[str, RevalidationRow | None] = field(default_factory=dict)
    blobs: dict[str, tuple[BlobRecord | None, frozenset[ContentEncoding]]] = field(
        default_factory=dict
    )
    stored: list[tuple[str, Promoted | BlobRecord | ProvsnapError]] = field(
        default_factory=list
    )
    attached: dict[str, tuple[object, ...]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    run_id: str = ""
    journal: bytes = b""
    left: list[str] = field(default_factory=list)

    @property
    def errors(self) -> tuple[BaseException, ...]:
        """Every error that reached a caller, the cancellation among them."""
        raised = [failure.raised for failure in self.failures]
        raised += [
            found for _, found in self.stored if isinstance(found, ProvsnapError)
        ]
        return (*(error for error in raised if error is not None), *self.interrupt)

    async def keep(
        self, target: str, action: Callable[[], Awaitable[Promoted | BlobRecord]]
    ) -> None:
        """Run a download that the store must keep, and keep what it gave or raised.

        The error is kept rather than raised, so that the sweep still runs
        first, even when a leak breaks the download.

        Args:
            target: The download's target.
            action: The download, a function with no arguments.
        """
        try:
            self.stored.append((target, await action()))
        except ProvsnapError as raised:
            self.stored.append((target, raised))

    async def keep_open(
        self,
        run: RunStore,
        group: GroupPolicy,
        downloads: Mapping[str, Request],
        blobs: Iterable[str],
    ) -> None:
        """Keep what the store holds while the run is open.

        The run's partial files stay, with their rows, until the run closes,
        and the catalog's log holds the rows that the run wrote while it is
        open.

        Args:
            run: The open run.
            group: The downloads' limit group.
            downloads: The request of each download, by its target.
            blobs: The raw digest of each blob that the run stored.
        """
        catalog = run.blobs.catalog
        for target, request in downloads.items():
            key = url_sha256(parse_url(request.url, group.origins).text)
            self.partials[target] = await catalog.partials(key)
            self.revalidations[target] = await catalog.revalidation(key)
        for raw in blobs:
            self.blobs[raw] = (await catalog.blob(raw), await catalog.encodings(raw))
        found = store_files(run.location, leave_out={SERVED_BYTES})
        self.files.update({f"open, {path}": data for path, data in found.items()})

    def keep_closed(self, run: RunStore) -> None:
        """Keep what the store holds once the run has closed.

        Args:
            run: The run, closed.
        """
        found = store_files(run.location, leave_out={SERVED_BYTES})
        self.files.update({f"closed, {path}": data for path, data in found.items()})
        self.run_id = run.run_id
        self.journal = (run.location / journal_path(run.run_id)).read_bytes()
        self.left = sorted(path.name for path in (run.location / TMP).iterdir())

    async def fail(
        self,
        error: type[ProvsnapError],
        message: str,
        action: Callable[[], Awaitable[object]],
    ) -> None:
        """Run an action that must fail, and keep what it raised.

        Args:
            error: The class of the error it must raise.
            message: The error's whole message.
            action: The action, a function with no arguments.
        """
        try:
            await action()
        except ProvsnapError as raised:
            self.failures.append(Failure(error, message, raised))
        else:
            self.failures.append(Failure(error, message, None))


def _policies(origins: Iterable[UrlOrigin]) -> PolicyTable:
    group = GroupPolicy(
        name=GROUP,
        hosts=tuple(
            Host(host=origin.host, port=origin.port, kind=HostKind.API)
            for origin in origins
        ),
        rate=DEFAULT.rate,
        connections=DEFAULT.connections,
    )
    return PolicyTable(groups=(group,), default=DEFAULT)


@asynccontextmanager
async def _open_store(base: Path, clock: FakeClock) -> AsyncGenerator[RunStore]:
    # Opens a new store in the test's own directory for the run, as the
    # engine will open the user's.
    async with open_run(
        {HOME_VARIABLE: str(base / "store")},
        platform="linux",
        home=base,
        access=Access(user=os.geteuid()),
        clock=clock,
        source=random.Random(NAMES_SEED),  # noqa: S311 - names of a test's store, not secrets
        notice=lambda notice: notice,
    ) as run:
        yield run


async def _download_into(
    run: RunStore, client: Transport, request: Request, group: GroupPolicy
) -> Promoted | BlobRecord:
    # Downloads a file into the store's partial file, and promotes it or takes
    # the stored blob that a 304 confirms, as the engine will.
    url = parse_url(request.url, group.origins)
    async with run.blobs.open_download(url, policy=group) as opened:
        answer = await download(
            client,
            request,
            policy=group,
            sink=opened.sink,
            limit=len(PAGE),
            partial=opened.partial,
            revalidate=opened.etag,
        )
        if isinstance(answer, NotModified):
            return await opened.take_stored(answer)
        return await opened.promote(answer)


async def _read(transport: Transport, request: Request) -> bytes:
    with anyio.fail_after(HANG_GUARD):
        async with transport.send(request) as response:
            return b"".join([chunk async for chunk in response.body])


async def _interrupt(client: Transport, request: Request, sweep: Sweep) -> None:
    # Cancels the work once the first byte of a body that never ends has
    # arrived, and keeps the cancellation that unwound the call.
    cancellation = anyio.get_cancelled_exc_class()
    with anyio.CancelScope() as scope:
        try:
            async with client.send(request) as response:
                async for _ in response.body:
                    scope.cancel()
        except cancellation as error:
            sweep.interrupt.append(error)
            raise
    assert scope.cancelled_caught


async def run_sweep(
    server: FaultServer, certificates: Certificates, base: Path
) -> Sweep:
    """Run every exchange of the sweep in a store, and keep what the sweep reads.

    Args:
        server: The fault server, running `_scenario()`.
        certificates: The session's certificates.
        base: The test's own directory, which holds the store and stands for
            the user's home directory.

    Returns:
        The failures, the cancellation, the events, the bodies read, and what
        the store holds.
    """
    origins = origins_of({name: server.port(name) for name in (MAIN, OTHER)})
    shown = {name: str(origin) for name, origin in origins.items()}
    policies = _policies(origins.values())
    environ = {"HTTPS_PROXY": server.proxy_url(RELAY, (PROXY_USER, CANARY))}
    credential = Credential(origin=origins[MAIN], header=KEY_HEADER, secret=CANARY)
    clock = FakeClock()
    sink = ListSink()
    sweep = Sweep()

    def get(target: str, *, attempts: int = 5) -> Request:
        return Request(
            method=Method.GET,
            url=f"{shown[MAIN]}{target}",
            response_class=ResponseClass.API,
            credential=credential,
            attempts_left=attempts,
        )

    def fetch(target: str) -> Request:
        return Request(
            method=Method.GET,
            url=f"{shown[MAIN]}{target}",
            response_class=ResponseClass.FILE,
            credential=credential,
            deadline=DEADLINE,
        )

    def broke(target: str) -> str:
        return f'the response to "{shown[MAIN]}{target}" broke the HTTP protocol'

    def redacted(target: str) -> str:
        return f"{shown[MAIN]}{target.partition('=')[0]}={MARK}"

    unbound = f"https://{LOCALHOST}:{server.port(UNBOUND)}"
    group = policies.groups[0]
    before = filters_before_opening()
    async with (
        _open_store(base, clock) as run,
        HttpTransport(
            origins.values(),
            environ=environ,
            policies=policies,
            ca_bundle=certificates.authority,
        ) as transport,
    ):
        sweep.attached = filters_gained(before)
        client = PoliteClient(
            transport,
            origins=origins.values(),
            policies=policies,
            politeness=Politeness(),
            stored=InMemoryStoredTime(),
            clock=clock,
            source=Steady(0.5),
            sink=tee(sink, run.journal.sink),
            info=transport.info,
        )

        def download_into(target: str) -> Awaitable[Promoted | BlobRecord]:
            return _download_into(run, client, fetch(target), group)

        async with client:

            async def work() -> None:
                for target in ("/retried", "/start"):
                    sweep.bodies[target] = await _read(client, get(target))
                await sweep.fail(
                    RetriesExhaustedError,
                    f'the request to "{shown[MAIN]}/broken" was answered with status'
                    " 500 on the last of its 2 attempts",
                    lambda: _read(client, get("/broken", attempts=2)),
                )
                sweep.bodies["/fine"] = await _read(client, get("/fine"))
                await sweep.fail(
                    RedirectRefusedError,
                    f'the redirect to "{unbound}/next?token={MARK}" is refused: its'
                    " origin is not one that this client may reach",
                    lambda: _read(client, get("/away")),
                )
                for target in ("/garbled", "/chunked", "/cut"):
                    await sweep.fail(
                        ProtocolError,
                        broke(target),
                        lambda target=target: _read(client, get(target, attempts=1)),
                    )
                for target in ("/missing", "/again"):
                    sweep.bodies[target] = await _read(client, get(target))
                await sweep.fail(
                    ResumeFailedError,
                    f'the download of "{redacted(BROKEN_FILE)}" needed more than'
                    f" {RESTARTS} restarts",
                    lambda: download_into(BROKEN_FILE),
                )
                await sweep.fail(
                    UpstreamError,
                    f'the download of "{redacted(GONE_FILE)}" was answered with status'
                    " 404, which it cannot use",
                    lambda: download_into(GONE_FILE),
                )
                # Stored, and then revalidated.
                await sweep.keep(KEPT_FILE, lambda: download_into(KEPT_FILE))
                await sweep.keep(KEPT_FILE, lambda: download_into(KEPT_FILE))
                await _interrupt(client, get("/trickle"), sweep)

            await run_scenario(clock, work)
        await sweep.fail(
            ProtocolError, broke("/direct"), lambda: _read(transport, get("/direct"))
        )
        await sweep.keep_open(
            run,
            group,
            {
                BROKEN_FILE: fetch(BROKEN_FILE),
                GONE_FILE: fetch(GONE_FILE),
                KEPT_FILE: fetch(KEPT_FILE),
            },
            (digest(KEPT),),
        )
    sweep.keep_closed(run)
    sweep.events = sink.events
    return sweep


def written(sweep: Sweep, records: Records) -> dict[str, str]:
    """Return every text that the sweep searches, by where it comes from.

    Args:
        sweep: What the run left.
        records: The log records it wrote.

    Returns:
        Each event as its `repr` and its JSON; each error's text, `repr`,
        attributes, and formatted traceback with its chain; and each
        download's partial and revalidation rows and each stored blob's row,
        as their `repr`. Each file of the store as its bytes are, and the
        journal's lines with their JSON escapes undone. Each log record,
        formatted.
    """
    texts: dict[str, str] = {}
    for number, event in enumerate(sweep.events):
        texts[f"event {number}"] = f"{event!r}\n{event.model_dump_json()}"
    for number, error in enumerate(sweep.errors):
        texts[f"error {number}"] = "\n".join(
            (
                str(error),
                repr(error),
                repr(vars(error)),
                "".join(traceback.format_exception(error)),
            )
        )
    for target, rows in sweep.partials.items():
        texts[f"partial rows of {target}"] = repr(rows)
    for target, row in sweep.revalidations.items():
        texts[f"revalidation row of {target}"] = repr(row)
    for raw, found in sweep.blobs.items():
        texts[f"blob row of {raw}"] = repr(found)
    for where, data in sweep.files.items():
        # Each byte as one character, so that no byte is lost or merged.
        texts[f"file {where}"] = data.decode("latin-1")
    texts["journal, decoded"] = journal_text(sweep.journal)
    for number, (name, text) in enumerate(records.kept):
        texts[f"record {number} of {name}"] = text
    return texts


def check_kept(sweep: Sweep, arrivals: Iterable[Arrival], main: str) -> None:
    """Check that the kept file was stored and then revalidated with its ETag.

    The catalog held its blob's row, its encoding, and its revalidation row,
    keyed by digests alone, so that the sweep read rows of each kind.

    Args:
        sweep: What the run left.
        arrivals: The server's arrivals.
        main: The first origin's URL.
    """
    kept = BlobRecord(
        raw_sha256=digest(KEPT), size=len(KEPT), content_sha256=digest(KEPT)
    )
    assert sweep.stored == [
        (KEPT_FILE, Promoted(blob=kept, healed=False)),
        (KEPT_FILE, kept),
    ]
    assert sweep.blobs == {
        kept.raw_sha256: (kept, frozenset({ContentEncoding.IDENTITY}))
    }
    assert sweep.revalidations == {
        BROKEN_FILE: None,
        GONE_FILE: None,
        KEPT_FILE: RevalidationRow(
            request_key=url_sha256(f"{main}{KEPT_FILE}"),
            raw_sha256=kept.raw_sha256,
            etag=KEPT_ETAG,
        ),
    }
    assert sweep.partials[KEPT_FILE] == ()
    assert [
        (arrival.header("If-None-Match"), arrival.body_sent)
        for arrival in arrivals
        if arrival.target == KEPT_FILE
    ] == [(None, len(KEPT)), (KEPT_ETAG, 0)]


async def test_no_output_of_a_run_holds_the_canary(
    fault_certificates: Certificates, every_record: Records, tmp_path: Path
) -> None:
    """Events, errors, tracebacks, records, and the store hold the canary in no form."""
    with FaultServer(_scenario(), fault_certificates) as server:
        sweep = await run_sweep(server, fault_certificates, tmp_path)
        arrivals = server.arrivals
        connections = server.connections
        other = server.url(OTHER, "")
        main = server.url(MAIN, "")
    texts = written(sweep, every_record)
    leaks = {
        where: sorted(
            form
            for form in forms(CANARY)
            if any(form in seen for seen in unquoted(text))
        )
        for where, text in texts.items()
    }
    assert {where: found for where, found in leaks.items() if found} == {}

    # The filter missed no logger: no record of `httpcore2` was kept, and
    # while the transport was open, its one filter was on every logger of the
    # libraries, those that no run writes to among them.
    assert [
        name
        for name, _ in every_record.kept
        if name == "httpcore2" or name.startswith("httpcore2.")
    ] == []
    assert set(LIBRARY_LOGGERS) <= set(sweep.attached)
    attached = sweep.attached["httpx2"]
    assert len(attached) == 1
    assert [
        name for name, gained in sorted(sweep.attached.items()) if gained != attached
    ] == []

    # The run met every failure as it should, and was interrupted.
    assert [failure.error for failure in sweep.failures] == [
        RetriesExhaustedError,
        RedirectRefusedError,
        ProtocolError,
        ProtocolError,
        ProtocolError,
        ResumeFailedError,
        UpstreamError,
        ProtocolError,
    ]
    for failure in sweep.failures:
        with raises_exactly(failure.error, failure.message):
            if failure.raised is not None:
                raise failure.raised
    (cancellation,) = sweep.interrupt
    assert isinstance(cancellation, anyio.get_cancelled_exc_class())
    assert sweep.bodies == {
        "/retried": b"retried",
        "/start": b"arrived",
        "/fine": b"fine",
        "/missing": PAGE,
        "/again": b"again",
    }
    assert isinstance(sweep.events[0], OpenedEvent)
    assert isinstance(sweep.events[-1], ClosedEvent)

    # The canary was in play: in the proxy's credentials, in the credential
    # that the first origin received, and in the query that the second one
    # received with no credential; the origin outside the binding saw nothing.
    token = base64.b64encode(f"{PROXY_USER}:{CANARY}".encode()).decode("ascii")
    tunnels = [arrival for arrival in arrivals if arrival.origin == RELAY]
    assert tunnels
    assert {arrival.header("Proxy-Authorization") for arrival in tunnels} == {
        f"Basic {token}"
    }
    assert {
        arrival.header(KEY_HEADER) for arrival in arrivals if arrival.origin == MAIN
    } == {CANARY}
    assert [
        (arrival.target, arrival.header(KEY_HEADER))
        for arrival in arrivals
        if arrival.origin == OTHER
    ] == [(NEXT, None)]
    assert [record.origin for record in connections if record.origin == UNBOUND] == []
    opened = sweep.events[0]
    assert isinstance(opened, OpenedEvent)
    assert {proxy.proxy_host for proxy in opened.transport.proxies} == {LOCALHOST}
    assert all(isinstance(proxy, ProxyInUse) for proxy in opened.transport.proxies)
    # The broken file's head was kept in its partial's row, holding the URL
    # with the canary in it only as its key; the missing file's never came.
    (broken,) = sweep.partials[BROKEN_FILE]
    key = url_sha256(f"{main}{BROKEN_FILE}")
    assert (broken.request_key, broken.final_url_key) == (key, key)
    assert sweep.partials[GONE_FILE] == ()
    check_kept(sweep, arrivals, main)
    # The sweep read the journal, the catalog with its log, and the partial
    # files while the run was open, and the whole journal and the catalog
    # once it had closed, when `tmp/` held nothing.
    journal = journal_path(sweep.run_id)
    catalog = CATALOG.as_posix()
    assert {
        f"open, {catalog}",
        *(f"open, {catalog}{suffix}" for suffix in SIDE_SUFFIXES),
        f"open, {journal}",
        f"closed, {catalog}",
        f"closed, {journal}",
    } <= set(sweep.files)
    assert any(where.startswith("open, tmp/partial-") for where in sweep.files)
    assert sweep.left == []
    # The journal holds the events that the list holds, event for event, after
    # its first line, which names the run.
    header, *lines = sweep.journal.splitlines()
    assert JournalHeader.model_validate_json(header).run_id == sweep.run_id
    assert [EVENTS.validate_json(line) for line in lines] == list(sweep.events)
    # The library's line for the hop was written, with the query redacted.
    assert (
        "httpx2",
        f'httpx2 INFO HTTP Request: GET {other}/next?token={MARK} "HTTP/1.1 200 OK"',
    ) in every_record.kept


_CLI_PLUGIN = """\
from collections.abc import AsyncIterator
from datetime import date
from types import MappingProxyType

import pyarrow as pa

from provsnap._ports import (
    AdapterContext,
    Ceilings,
    ColumnRole,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap.sources import BaseAdapter

SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
    ]
)
ROLES = MappingProxyType(
    {{
        "_id": ColumnRole(role="key"),
        "_public_on": ColumnRole(
            role="date.public", basis="first_public", bound="exact", accession=True
        ),
    }}
)


class CanaryAdapter(BaseAdapter):
    id = "canary"
    hosts = ({host!r},)
    normalize_version = 1
    record_sets = MappingProxyType(
        {{
            "canary.items": RecordSetDeclaration(
                schema=SCHEMA,
                roles=ROLES,
                hashed=frozenset(SCHEMA.names),
                id_prefix="canary.item",
                tier="forward",
                inputs="observed",
                selected_by="item",
            ),
        }}
    )
    selection = SelectionRule(
        parts=frozenset({{"ids"}}),
        id_pattern="^[a-z0-9]+$",
        default_record_sets=frozenset({{"items"}}),
    )
    ceilings = Ceilings(
        max_requests=MappingProxyType({{{host!r}: 10}}), max_bytes=1 << 20
    )

    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        del context, source
        return Resolution(releases=None)

    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        del context, source, pin
        return Plan(
            requests=(
                PlannedRequest(
                    url={url!r},
                    response_class=ResponseClass.API,
                    normalized=True,
                ),
            ),
            missing={{}},
        )

    async def normalize(
        self,
        context: AdapterContext,
        source: NormalizedSource,
        retrieved: Retrieved,
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        del context, source, retrieved
        yield (
            "canary.items",
            pa.RecordBatch.from_pydict(
                {{
                    "_id": ["canary.item:a001"],
                    "_public_on": [date(2026, 1, 1)],
                    "_public_precision": ["day"],
                    "item": ["a001"],
                }},
                schema=SCHEMA,
            ),
        )
"""


def _install_canary_plugin(base: Path, host: str, url: str) -> Path:
    # Install a throwaway plugin distribution on the child's import path.
    plugins = base / "plugins"
    dist = plugins / "canary_plugin-1.0.dist-info"
    dist.mkdir(parents=True)
    (plugins / "canary_plugin.py").write_text(
        _CLI_PLUGIN.format(host=host, url=url), encoding="utf-8"
    )
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: canary-plugin\nVersion: 1.0\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        "[provsnap.sources]\ncanary = canary_plugin:CanaryAdapter\n",
        encoding="utf-8",
    )
    return plugins


def _run_cli(
    base: Path,
    args: list[str],
    *,
    extra_env: Mapping[str, str],
    extra_paths: tuple[Path, ...] = (),
) -> subprocess.CompletedProcess[str]:
    env = environment_with_paths(TESTS_ROOT.parent / "src", *extra_paths)
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "PROVSNAP_CONTACT",
        "PROVSNAP_CA_BUNDLE",
        "PROVSNAP_HOST_LOCKS",
        "PROVSNAP_STORE_SHARED",
    ):
        env.pop(key, None)
    env.update(extra_env)
    return subprocess.run(  # noqa: S603 - runs this interpreter with fixed arguments
        [sys.executable, "-m", "provsnap", *args],
        env=env,
        cwd=base,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HANG_GUARD,
        check=False,
    )


def _sweep_texts(texts: Mapping[str, str]) -> dict[str, list[str]]:
    secret_forms = forms(CANARY)
    found: dict[str, list[str]] = {}
    for where, text in texts.items():
        leaked = sorted(
            form
            for form in secret_forms
            if any(form in seen for seen in unquoted(text))
        )
        if leaked:
            found[where] = leaked
    return found


def test_no_output_of_lock_or_verify_holds_the_canary(
    fault_certificates: Certificates, tmp_path: Path
) -> None:
    """`lock` and `verify` (text and `--json`) leak the canary in no file or stream."""
    query_target = f"/items.json?token={CANARY}"
    scenario = Scenario(
        origins=(Origin(MAIN),),
        proxies=(Proxy(RELAY, credentials=(PROXY_USER, CANARY)),),
        routes=(Route(MAIN, "GET", query_target, (Reply(200, body=b'{"ok":true}'),)),),
    )
    home = tmp_path / "home"
    state = tmp_path / "state"
    store = tmp_path / "store"
    home.mkdir()
    state.mkdir()

    with FaultServer(scenario, fault_certificates) as server:
        host = server.url(MAIN, "")
        url = f"{host}{query_target}"
        plugins = _install_canary_plugin(tmp_path, host, url)
        proxy = (
            f"http://{PROXY_USER}:{quote(CANARY, safe='')}@"
            f"{LOCALHOST}:{server.port(RELAY)}"
        )
        common_env = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(state),
            HOME_VARIABLE: str(store),
            "PROVSNAP_CA_BUNDLE": str(fault_certificates.authority),
            "HTTPS_PROXY": proxy,
        }
        recipe = tmp_path / "recipe.toml"
        recipe.write_text(
            'name = "canary-sweep"\nversion = "1"\n\n[[source]]\nid = "canary"\n\n'
            '[source.select]\nids = ["a001"]\n',
            encoding="utf-8",
        )
        lock_text = tmp_path / "text.lock"
        lock_json = tmp_path / "json.lock"

        run_lock_text = _run_cli(
            tmp_path,
            ["lock", str(recipe), "--output", str(lock_text)],
            extra_env=common_env,
            extra_paths=(plugins,),
        )
        assert run_lock_text.returncode == 0, run_lock_text.stderr

        run_lock_json = _run_cli(
            tmp_path,
            ["lock", str(recipe), "--output", str(lock_json), "--json"],
            extra_env=common_env,
            extra_paths=(plugins,),
        )
        assert run_lock_json.returncode == 0, run_lock_json.stderr

        run_verify_text = _run_cli(
            tmp_path, ["verify", str(lock_text)], extra_env=common_env
        )
        assert run_verify_text.returncode == 0, run_verify_text.stderr

        run_verify_json = _run_cli(
            tmp_path, ["verify", str(lock_json), "--json"], extra_env=common_env
        )
        assert run_verify_json.returncode == 0, run_verify_json.stderr

        # Sweep failing CLI runs too: canary in an ID file and in an unusable proxy.
        bad_recipe = tmp_path / "bad.toml"
        (tmp_path / "bad_ids.txt").write_text(f"{CANARY}\n", encoding="utf-8")
        bad_recipe.write_text(
            'name = "bad-id"\nversion = "1"\n\n[[source]]\nid = "fixture"\n'
            'as_of = 2026-06-01\n\n[source.select]\nids_file = "bad_ids.txt"\n',
            encoding="utf-8",
        )
        bad_id_text = _run_cli(
            tmp_path, ["lock", str(bad_recipe)], extra_env=common_env
        )
        assert bad_id_text.returncode == 2
        bad_id_json = _run_cli(
            tmp_path, ["lock", str(bad_recipe), "--json"], extra_env=common_env
        )
        assert bad_id_json.returncode == 2

        bad_proxy_env = {**common_env, "HTTPS_PROXY": f"ftp://user:{CANARY}@proxy:8080"}
        bad_proxy_json = _run_cli(
            tmp_path,
            ["lock", str(recipe), "--json"],
            extra_env=bad_proxy_env,
            extra_paths=(plugins,),
        )
        assert bad_proxy_json.returncode == 2

        arrivals = server.arrivals

    # Confirm the canary actually traveled in both the proxy header and query string.
    token = base64.b64encode(f"{PROXY_USER}:{CANARY}".encode()).decode("ascii")
    assert any(
        arrival.origin == RELAY
        and arrival.header("Proxy-Authorization") == f"Basic {token}"
        for arrival in arrivals
    )
    assert any(
        arrival.origin == MAIN and arrival.target == query_target
        for arrival in arrivals
    )

    texts: dict[str, str] = {
        "lock text stdout": run_lock_text.stdout,
        "lock text stderr": run_lock_text.stderr,
        "lock json stdout": run_lock_json.stdout,
        "lock json stderr": run_lock_json.stderr,
        "verify text stdout": run_verify_text.stdout,
        "verify text stderr": run_verify_text.stderr,
        "verify json stdout": run_verify_json.stdout,
        "verify json stderr": run_verify_json.stderr,
        "bad id text stdout": bad_id_text.stdout,
        "bad id text stderr": bad_id_text.stderr,
        "bad id json stdout": bad_id_json.stdout,
        "bad id json stderr": bad_id_json.stderr,
        "bad proxy json stdout": bad_proxy_json.stdout,
        "bad proxy json stderr": bad_proxy_json.stderr,
        "lock text file": lock_text.read_bytes().decode("latin-1"),
        "lock json file": lock_json.read_bytes().decode("latin-1"),
    }
    for path in sorted(store.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(store)
        if rel.parts and rel.parts[0] == SERVED_BYTES:
            continue
        texts[f"store {rel.as_posix()}"] = path.read_bytes().decode("latin-1")

    assert _sweep_texts(texts) == {}
