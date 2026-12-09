# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The interrupt test: Ctrl-C ends a synchronous download, and leaves nothing behind.

A child process calls the bridge for a download, through the real transport
and the polite client, of a file whose body trickles from the fault server
without end, and lets the `KeyboardInterrupt` end it (ADR 0009). The child
installs a handler of `SIGINT` that raises the `KeyboardInterrupt` as
Python's own does, so that a process started with `SIGINT` ignored, as a job
in the background of a shell is, is still interrupted. The handler raises it
once and ignores later signals, so that the signals that the parent sends
again cannot cut short the bridge's cleanup. The child prints that it is
ready from inside the work, once the first byte of the body has reached the
download's sink, so that no signal comes before the bridge waits.

The parent then sends `SIGINT` until the child exits, because a signal that
lands just as the bridge starts to wait can go unseen until the work ends.
Before it dies, the child lets anyio's worker threads end and reports, on
its standard output, how the download ended, the events of the client, its
sink, and every thread still running but trio's idle cached workers. The
test asserts that `SIGINT` ended the child, that the last event is `closed`,
that the download never returned and its sink never held the whole file,
and that no thread survived. It also asserts that what unwound the download
was the cancellation that the bridge asked for, and not an error of the
cleanup on the way out. No duration is measured: each wait has a hang guard
only.
"""

import json
import select
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import FrameType
from typing import override

import anyio

from fakes.partial import InMemoryPartial
from fakes.sinks import ListSink
from fakes.stored_time import InMemoryStoredTime
from fault.harness import (
    HANG_GUARD,
    Steady,
    let_workers_end,
    surviving_threads,
)
from fault.scenarios import Framing, Origin, Route, Scenario, Trickle, strong_etag
from fault.server import (
    TESTS_ROOT,
    Certificates,
    FaultServer,
    environment_with_paths,
    installs_the_guard,
)
from provsnap._clock import SystemClock
from provsnap._engine.bridge import Backend, run_blocking
from provsnap._net.client import PoliteClient
from provsnap._net.download import download
from provsnap._net.limiter import Politeness
from provsnap._net.policy import (
    DEFAULT,
    GroupPolicy,
    Host,
    HostKind,
    PolicyTable,
    ResumeRule,
)
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin
from provsnap._ports import Method, Request, ResponseClass

CHILD_COMMAND = "from fault.test_interrupt import child; raise SystemExit(child())"
"""What the child process runs."""

READY = "ready"
"""The line that the child prints once the download has begun."""

TARGET = "/endless.bin"
"""The file whose body never ends."""

LENGTH = 1 << 30
"""The length that the file declares, which the trickle never reaches."""

DEADLINE = 120.0
"""The child's deadline for the download, which the interrupt comes before."""

RESEND = 0.5
"""How long the parent waits for the child to exit before it sends `SIGINT`
again: a hang guard for one signal, never a measure."""


class _Marked(InMemoryPartial):
    """A sink that prints the ready line when its first bytes arrive."""

    @override
    def append(self, data: bytes) -> None:
        first = not self.held()
        super().append(data)
        if first:
            sys.stdout.write(f"{READY}\n")
            sys.stdout.flush()


def _policies(origin: UrlOrigin) -> tuple[PolicyTable, GroupPolicy]:
    group = GroupPolicy(
        name="endless",
        hosts=(
            Host(
                host=origin.host,
                port=origin.port,
                kind=HostKind.FILE,
                resume=ResumeRule.STRONG_ETAG,
            ),
        ),
        rate=DEFAULT.rate,
        connections=DEFAULT.connections,
    )
    return PolicyTable(groups=(group,), default=DEFAULT), group


def child() -> int:
    """Download through the bridge until Ctrl-C, and report how it ended.

    It reads its settings from the JSON of its one argument: the server's
    port, the file of the authority to trust, and the backend. Its report is
    one line of JSON on its standard output, after the ready line.

    Returns:
        0, though the `KeyboardInterrupt` ends it first.
    """
    settings = json.loads(sys.argv[1])
    raised: list[bool] = []

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        if not raised:
            raised.append(True)
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, interrupt)
    before = set(threading.enumerate())
    origin = UrlOrigin("localhost", int(settings["port"]))
    policies, group = _policies(origin)
    sink = ListSink()
    partial = _Marked()
    returned: list[bool] = []
    unwound: list[str] = []

    async def work() -> None:
        async with HttpTransport(
            [origin],
            environ={},
            policies=policies,
            ca_bundle=Path(settings["authority"]),
        ) as transport:
            client = PoliteClient(
                transport,
                origins=[origin],
                policies=policies,
                politeness=Politeness(),
                stored=InMemoryStoredTime(),
                clock=SystemClock(),
                source=Steady(0.5),
                sink=sink,
                info=transport.info,
            )
            async with client:
                request = Request(
                    method=Method.GET,
                    url=f"{origin}{TARGET}",
                    response_class=ResponseClass.FILE,
                    deadline=DEADLINE,
                )
                try:
                    await download(
                        client, request, policy=group, sink=partial, limit=LENGTH
                    )
                except BaseException as error:
                    # What unwound the download: the work's cancellation, which
                    # the bridge asked for.
                    unwound.append(_kind(error))
                    raise
                returned.append(True)

    backend: Backend = "trio" if settings["backend"] == "trio" else "asyncio"
    try:
        run_blocking(work, backend=backend)
    finally:
        let_workers_end(before)
        report = {
            "returned": bool(returned),
            "unwound": unwound,
            "events": [event.kind for event in sink.events],
            "held": partial.held(),
            "promoted": partial.promoted is not None,
            "threads": [thread.name for thread in surviving_threads(before)],
        }
        sys.stdout.write(json.dumps(report) + "\n")
        sys.stdout.flush()
    return 0


def _kind(error: BaseException) -> str:
    # The backend's cancellation by its role, and any other error by its class.
    if isinstance(error, anyio.get_cancelled_exc_class()):
        return "cancellation"
    return f"{type(error).__module__}.{type(error).__qualname__}: {error}"


def _scenario() -> Scenario:
    endless = Trickle(
        headers=(("ETag", strong_etag("endless")),),
        interval=0.01,
        framing=Framing.LENGTH,
        declared_length=LENGTH,
    )
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", TARGET, (endless,)),)
    )


def _environment() -> dict[str, str]:
    # This process's environment, with the tests first on the path.
    return environment_with_paths(TESTS_ROOT)


def _start(
    server: FaultServer, certificates: Certificates, backend: str
) -> subprocess.Popen[bytes]:
    settings = {
        "port": server.port("main"),
        "authority": str(certificates.authority),
        "backend": backend,
    }
    # The command is this interpreter running this module, with settings that
    # this test chose.
    return subprocess.Popen(  # noqa: S603 - see the comment above
        [sys.executable, "-c", CHILD_COMMAND, json.dumps(settings)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_environment(),
    )


def _ready(process: subprocess.Popen[bytes]) -> bytes:
    if process.stdout is None:
        msg = "the child has no standard output"
        raise AssertionError(msg)
    readable, _, _ = select.select([process.stdout], [], [], HANG_GUARD)
    return process.stdout.readline() if readable else b""


def _interrupt(process: subprocess.Popen[bytes]) -> None:
    # Sends `SIGINT` again until the child exits; the bound only keeps a
    # defect from hanging the suite.
    for _ in range(int(HANG_GUARD / RESEND)):
        process.send_signal(signal.SIGINT)
        try:
            process.wait(RESEND)
        except subprocess.TimeoutExpired:
            continue
        return
    process.kill()
    process.wait()
    msg = "the child did not end on SIGINT"
    raise AssertionError(msg)


def test_ctrl_c_ends_a_synchronous_download_and_leaves_nothing_running(
    fault_certificates: Certificates, anyio_backend: str
) -> None:
    """The child dies of the signal, its client closed, its file incomplete."""
    with FaultServer(_scenario(), fault_certificates) as server:
        process = _start(server, fault_certificates, anyio_backend)
        try:
            ready = _ready(process)
            if ready == f"{READY}\n".encode():
                _interrupt(process)
        finally:
            if process.poll() is None:
                process.kill()
            output, errors = process.communicate()
    assert ready == f"{READY}\n".encode(), errors.decode(errors="replace")
    assert process.returncode == -signal.SIGINT, errors.decode(errors="replace")
    (line,) = output.decode().splitlines()
    report = json.loads(line)
    assert report["events"][0] == "opened"
    assert report["events"][-1] == "closed"
    assert report["returned"] is False
    assert report["unwound"] == ["cancellation"]
    assert report["promoted"] is False
    assert 0 < report["held"] < LENGTH
    assert report["threads"] == []
    assert errors.decode().splitlines()[-1] == "KeyboardInterrupt"


def test_the_child_installs_the_network_guard() -> None:
    """The child keeps the session's path, through which it installs the guard."""
    assert installs_the_guard(_environment())
