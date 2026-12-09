# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The interrupt test with a real store: Ctrl-C ends a download, and the store keeps it.

A child process opens a store of its own, as a run does, and calls the
engine's bridge for a download into the store's partial file (ADR 0009,
ADR 0075). The download goes through the real transport and the polite
client, whose sink is the run's journal (ADR 0079). Its file's body trickles
from the fault server without end, from a host that resumes with a strong
ETag. The child installs a handler of `SIGINT` that raises
`KeyboardInterrupt` once, as Python's own does, and ignores later signals,
so that the signals that the test sends again cannot cut short the bridge's
cleanup. It says `ready` once the first byte of the body is in the partial,
so that no signal comes before the bridge waits, and the test then sends
`SIGINT` until the child ends.

A Ctrl-C reaches the run through the bridge as a cancellation. So the run
ends by something other than its own normal return, and keeps the partial
that a later run could resume, with its row. The test asserts that the
signal ended the child, after its cleanup:

- The last line of the run's journal is the client's `closed` event.
- The partial was not promoted: there is no blob and no blob row.
- The store lock was let go, as the child finds once its run has closed and
  before it ends; the system lets a process's locks go when it ends, so only
  the child itself can tell.
- `tmp/` holds only that partial, with the row that keys it by the request's
  URL and keeps its head. The store checker, the store's independent
  witness, finds the store as a store at rest must be.
- No thread outlived the work but trio's idle cached workers, and what
  unwound the download was the cancellation that the bridge asked for.

No duration is measured: each wait has a hang guard only.
"""

import fcntl
import os
import signal
import threading
from pathlib import Path
from types import FrameType

import anyio

from fault.harness import (
    FILES,
    HANG_GUARD,
    StartChildServer,
    let_workers_end,
    surviving_threads,
)
from fault.scenarios import (
    LOCALHOST,
    Framing,
    Origin,
    Route,
    Scenario,
    Trickle,
    strong_etag,
)
from fault.server import Certificates
from fault.store_child import (
    LIMIT,
    Config,
    Marked,
    Running,
    catalog_rows,
    composed,
    read_config,
    say,
    started,
)
from provsnap._engine.bridge import Backend, run_blocking
from provsnap._net.download import download, url_sha256
from provsnap._net.events import EVENTS, ClosedEvent, OpenedEvent
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._store.layout import (
    BLOBS,
    HOME_VARIABLE,
    STORE_LOCK,
    TMP,
    journal_path,
)
from provsnap._store.store import RunOptions
from storecheck import Temporary, check_store

CHILD_COMMAND = (
    "from fault.test_store_interrupt import child; raise SystemExit(child())"
)
"""What the child process runs, given the path of its configuration."""

TARGET = "/files/endless.bin"
"""The file whose body never ends."""

LENGTH = 1 << 20
"""The length that the file declares, which the trickle never reaches."""

ETAG = strong_etag("endless")
"""The file's strong ETag, with which its host resumes it."""

RATE = 50.0
"""The rate of the file host's group: an interval of 20 milliseconds."""

RESEND = 0.5
"""How long the test waits for the child to end before it sends `SIGINT`
again: a hang guard for one signal, never a measure."""


def child() -> int:
    """Download through the bridge into a real store until Ctrl-C, and report.

    It reads its configuration from the file that its one argument names.
    Its `done` line says whether the download returned, what unwound it,
    whether the store lock is free once the run has closed, and each thread
    still running but trio's idle cached workers.

    Returns:
        0, though the `KeyboardInterrupt` ends it first.
    """
    config = read_config()
    raised: list[bool] = []

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        if not raised:
            raised.append(True)
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, interrupt)
    before = set(threading.enumerate())
    returned: list[bool] = []
    unwound: list[str] = []

    async def work() -> None:
        (target,) = config.targets
        async with composed(config, RunOptions()) as run:
            request = run.request(target)
            url = parse_url(request.url, run.group.origins)
            async with run.run.blobs.open_download(url, policy=run.group) as opened:
                try:
                    await download(
                        run.client,
                        request,
                        policy=run.group,
                        sink=Marked(opened.sink, 1),
                        limit=LIMIT,
                        partial=opened.partial,
                        revalidate=opened.etag,
                    )
                except BaseException as error:
                    # What unwound the download: the work's cancellation, which
                    # the bridge asked for.
                    unwound.append(_kind(error))
                    raise
                returned.append(True)

    backend: Backend = "trio" if config.backend == "trio" else "asyncio"
    try:
        run_blocking(work, backend=backend)
    finally:
        let_workers_end(before)
        say(
            "done",
            returned=bool(returned),
            unwound=unwound,
            lock_free=_lock_is_free(Path(os.environ[HOME_VARIABLE])),
            threads=[thread.name for thread in surviving_threads(before)],
        )
    return 0


def _kind(error: BaseException) -> str:
    # The backend's cancellation by its role, and any other error by its class.
    if isinstance(error, anyio.get_cancelled_exc_class()):
        return "cancellation"
    return f"{type(error).__module__}.{type(error).__qualname__}: {error}"


def _scenario() -> Scenario:
    endless = Trickle(
        headers=(("ETag", ETAG),),
        interval=0.01,
        framing=Framing.LENGTH,
        declared_length=LENGTH,
    )
    return Scenario(
        origins=(Origin(FILES),), routes=(Route(FILES, "GET", TARGET, (endless,)),)
    )


def _interrupt(running: Running) -> int:
    # Sends `SIGINT` again until the child ends, since a signal that lands
    # just as the bridge starts to wait can go unseen until the work ends;
    # the bound only keeps a defect from hanging the suite.
    for _ in range(int(HANG_GUARD / RESEND)):
        running.signal(signal.SIGINT)
        status = running.wait(RESEND)
        if status is not None:
            return status
    msg = "the child did not end on SIGINT"
    raise AssertionError(msg)


def _lock_is_free(location: Path) -> bool:
    # Whether `gc` could take the store lock exclusively now. A lock belongs
    # to its open file, so a new open contends with the run's own open of
    # the file, even in the run's own process.
    handle = os.open(location / STORE_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(handle)
    return True


def test_ctrl_c_ends_a_download_into_the_store_and_keeps_its_partial(
    tmp_path: Path,
    fault_certificates: Certificates,
    fault_child_server: StartChildServer,
    anyio_backend: str,
) -> None:
    """The child dies of the signal, its journal closed, its partial kept."""
    location = tmp_path / "store"
    (tmp_path / "home").mkdir()
    server = fault_child_server(_scenario())
    port = server.ports[FILES]
    config = Config(
        backend=anyio_backend,
        authority=fault_certificates.authority,
        ports=((FILES, port),),
        targets=(TARGET,),
        rate=RATE,
        seed="store interrupt",
    )
    with started(
        tmp_path, "interrupted", config, location, command=CHILD_COMMAND
    ) as running:
        running.until("ready")
        status = _interrupt(running)
        running.finish()
    server.close()
    arrivals = server.arrivals
    errors = running.errors()
    assert status == -signal.SIGINT, errors
    assert errors.splitlines()[-1] == "KeyboardInterrupt"
    (done,) = running.said("done")
    assert done == {
        "event": "done",
        "returned": False,
        "unwound": ["cancellation"],
        "lock_free": True,
        "threads": [],
    }
    # The client opened and closed, and its `closed` event is the journal's
    # last line.
    (opened,) = running.said("opened")
    run_id = str(opened["run_id"])
    lines = (location / journal_path(run_id)).read_bytes().splitlines()
    events = [EVENTS.validate_json(line) for line in lines[1:]]
    assert isinstance(events[0], OpenedEvent)
    assert isinstance(events[-1], ClosedEvent)
    # Nothing was promoted.
    assert [path for path in (location / BLOBS).rglob("*") if path.is_file()] == []
    # `tmp/` holds the one partial, with its row and its head, which a later
    # run can resume; the store is at rest otherwise.
    held = sorted((location / TMP).iterdir())
    assert [path.name.startswith("partial-") for path in held] == [True]
    (partial,) = held
    assert 0 < partial.stat().st_size < LENGTH
    origin = UrlOrigin(LOCALHOST, port)
    key = url_sha256(parse_url(f"{origin}{TARGET}", {origin}).text)
    rows = catalog_rows(
        location,
        tmp_path / "catalog",
        "SELECT name, request_key, length, etag, final_url_key FROM partials",
    )
    assert rows == [(partial.name, key, LENGTH, ETAG, key)]
    assert (
        catalog_rows(location, tmp_path / "blobs", "SELECT raw_sha256 FROM blobs") == []
    )
    assert (
        check_store(location, temporaries=(Temporary.PARTIAL,), root_created=True) == []
    )
    # The server saw the one request, which asked for no range.
    assert [(arrival.target, arrival.header("Range")) for arrival in arrivals] == [
        (TARGET, None)
    ]
