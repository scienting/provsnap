# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the host-lock files, `provsnap._net.hostlock`, in one process.

The default directory is tested as a function, with no disk. The files are
tested on the disk, in temporary directories. The tests cover what one update
reads and stores, the text of the file, and the lock against another holder
and against the threads of the process. They also cover each directory and
file that is refused.
The test with two processes is `test_hostlock_processes.py`.
"""

import fcntl
import os
import stat
import tempfile
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from fakes.stored_time import InMemoryStoredTime
from provsnap._core.errors import InternalError
from provsnap._net.errors import HostLockUnusableError
from provsnap._net.hostlock import (
    DIRECTORY_MODE,
    FILE_MODE,
    HostLockFiles,
    check_lock_directory,
    lock_directory,
)
from provsnap._net.policy import POLICIES, PUBCHEM, RCSB_API
from provsnap._net.urls import UrlOrigin

if TYPE_CHECKING:
    from provsnap._net.limiter import StoredTime

HOME = Path("/home/ada")
START = datetime(2026, 12, 1, 9, 30, 0, 250000, tzinfo=UTC)
GROUP = PUBCHEM.name
TEXT = b"2026-12-01T09:30:00.250000Z\n"
"""The text of a file that holds `START`."""


@pytest.fixture
def no_umask() -> Iterator[None]:
    """Clear the process's `umask` for the test, so a file's mode is what was asked.

    Yields:
        Nothing; the `umask` is zero while the test runs.
    """
    previous = os.umask(0)
    try:
        yield
    finally:
        os.umask(previous)


@contextmanager
def held(path: Path) -> Generator[None]:
    """Hold a file's lock through an open file of its own, as another process would.

    Args:
        path: The host-lock file, which must exist.

    Yields:
        Nothing; the lock is held while the block runs.
    """
    handle = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(handle)


def is_free(path: Path) -> bool:
    """Say whether nobody holds a file's lock.

    Args:
        path: The host-lock file.

    Returns:
        Whether the lock could be taken, which this call then lets go.
    """
    handle = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(handle)
    return True


def read_back(files: HostLockFiles, group: str = GROUP) -> datetime | None:
    """Return a group's stored time, through an update that keeps it.

    Args:
        files: The host-lock files.
        group: The limit group's name.

    Returns:
        What the update was handed.
    """
    seen: list[datetime | None] = []

    def keep(stored: datetime | None) -> datetime | None:
        seen.append(stored)
        return stored

    assert files.update(group, keep) is True
    return seen[0]


def status(mode: int, uid: int) -> os.stat_result:
    """Build what `os.stat` would say of a file with this mode and owner.

    Args:
        mode: The file's type and permission bits.
        uid: The owner's user ID.

    Returns:
        The status, with every other field zero.
    """
    return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))


# The default directory, as a function of its arguments


@pytest.mark.parametrize(
    ("environ", "platform", "expected"),
    [
        ({"XDG_STATE_HOME": "/state"}, "linux", "/state/provsnap/host-locks"),
        ({"XDG_STATE_HOME": "/state/"}, "linux", "/state/provsnap/host-locks"),
        ({}, "linux", "/home/ada/.local/state/provsnap/host-locks"),
        ({"XDG_STATE_HOME": ""}, "linux", "/home/ada/.local/state/provsnap/host-locks"),
        ({"XDG_STATE_HOME": "/s"}, "freebsd14", "/s/provsnap/host-locks"),
        (
            {"XDG_STATE_HOME": "/state"},
            "darwin",
            "/home/ada/Library/Application Support/provsnap/host-locks",
        ),
        ({}, "darwin", "/home/ada/Library/Application Support/provsnap/host-locks"),
    ],
)
def test_the_default_directory(
    environ: dict[str, str], platform: str, expected: str
) -> None:
    """The state directory that the variable names, or its default, or macOS's."""
    assert lock_directory(environ, platform, HOME).as_posix() == expected


@pytest.mark.parametrize("named", ["state", "./state", "~/state", "state/../x"])
def test_a_state_directory_that_is_not_absolute_is_ignored(named: str) -> None:
    """The XDG specification asks that a relative path be ignored, so it is."""
    directory = lock_directory({"XDG_STATE_HOME": named}, "linux", HOME)
    assert directory.as_posix() == "/home/ada/.local/state/provsnap/host-locks"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("environ", [{}, {"XDG_STATE_HOME": "/state"}])
def test_the_override_wins_on_every_platform(
    environ: dict[str, str], platform: str
) -> None:
    """One argument moves the directory, whatever the default would be."""
    override = Path("/elsewhere/locks")
    assert lock_directory(environ, platform, HOME, override) == override


def test_the_default_reads_only_its_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the process's environment, the working directory, or the store."""
    monkeypatch.setenv("XDG_STATE_HOME", "/process/state")
    monkeypatch.setenv("HOME", "/process/home")
    monkeypatch.chdir(tmp_path)
    environ = {"PROVSNAP_HOME": str(tmp_path / "store"), "HOME": "/other"}
    assert lock_directory(environ, "linux", HOME) == Path(
        "/home/ada/.local/state/provsnap/host-locks"
    )
    environ["XDG_STATE_HOME"] = "/mapping/state"
    assert lock_directory(environ, "linux", HOME) == Path(
        "/mapping/state/provsnap/host-locks"
    )
    assert list(tmp_path.iterdir()) == []


def test_the_default_touches_no_disk(tmp_path: Path) -> None:
    """The function creates nothing, even where its directory would lie."""
    directory = lock_directory(
        {"XDG_STATE_HOME": str(tmp_path / "state")}, "linux", HOME
    )
    assert directory == tmp_path / "state" / "provsnap" / "host-locks"
    assert list(tmp_path.iterdir()) == []


# What an update reads and stores


def test_an_update_hands_on_the_stored_time_and_stores_what_it_returns(
    tmp_path: Path,
) -> None:
    """The first update sees no time; each later one sees the time stored last."""
    files = HostLockFiles(tmp_path / "locks")
    seen: list[datetime | None] = []

    def admit(stored: datetime | None) -> datetime:
        seen.append(stored)
        return (stored or START) + timedelta(seconds=0.25)

    assert files.update(GROUP, admit) is True
    assert files.update(GROUP, admit) is True
    assert seen == [None, START + timedelta(seconds=0.25)]
    assert read_back(files) == START + timedelta(seconds=0.5)


def test_a_stored_time_comes_back_in_utc(tmp_path: Path) -> None:
    """An aware time in another zone is stored as its instant, and read in UTC."""
    files = HostLockFiles(tmp_path / "locks")
    eastern = START.astimezone(timezone(timedelta(hours=-5)))
    assert files.update(GROUP, lambda _: eastern) is True
    stored = read_back(files)
    assert stored == START
    assert stored is not None
    assert stored.tzinfo is UTC


def test_the_file_holds_the_time_as_text(tmp_path: Path) -> None:
    """The date and time to the microsecond, a `Z`, and a newline."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    assert files.lock_file(GROUP).read_bytes() == TEXT
    early = datetime(1, 1, 1, tzinfo=UTC)
    assert files.update(GROUP, lambda _: early) is True
    assert files.lock_file(GROUP).read_bytes() == b"0001-01-01T00:00:00.000000Z\n"


def test_storing_no_time_empties_the_file_and_keeps_it(tmp_path: Path) -> None:
    """The file stays where it is, so that nobody's lock on it is split."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    assert files.update(GROUP, lambda _: None) is True
    assert files.lock_file(GROUP).read_bytes() == b""
    assert read_back(files) is None


def test_a_time_far_ahead_is_handed_on_as_it_is(tmp_path: Path) -> None:
    """The files apply no rule to a time; that is the limiter's to do."""
    files = HostLockFiles(tmp_path / "locks")
    far = START + timedelta(days=3650)
    assert files.update(GROUP, lambda _: far) is True
    assert read_back(files) == far


def test_each_group_has_a_file_named_for_it(tmp_path: Path) -> None:
    """A listed group's file has its name; an unlisted host's, its host and port."""
    files = HostLockFiles(tmp_path / "locks")
    unlisted = POLICIES.group_for(UrlOrigin("files.example.org", 8443)).name
    later = START + timedelta(seconds=1)
    assert files.update(PUBCHEM.name, lambda _: START) is True
    assert files.update(RCSB_API.name, lambda _: later) is True
    assert files.update(unlisted, lambda _: None) is True
    assert sorted(path.name for path in files.directory.iterdir()) == [
        "files.example.org_8443",
        "pubchem",
        "rcsb-api",
    ]
    assert files.lock_file(PUBCHEM.name) == tmp_path / "locks" / "pubchem"
    assert read_back(files, PUBCHEM.name) == START
    assert read_back(files, RCSB_API.name) == later


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(b"", id="empty"),
        pytest.param(TEXT[:-1], id="no-line-feed"),
        pytest.param(TEXT[:20], id="cut-short"),
        pytest.param(TEXT + TEXT, id="twice"),
        pytest.param(TEXT + b" ", id="trailing-space"),
        pytest.param(b" " + TEXT, id="leading-space"),
        pytest.param(TEXT.replace(b"\n", b"\r\n"), id="crlf"),
        pytest.param(b"2026-12-01T09:30:00.250000+00:00\n", id="offset"),
        pytest.param(b"2026-12-01T09:30:00Z\n", id="no-microseconds"),
        pytest.param(b"2026-12-01 09:30:00.250000Z\n", id="space-for-t"),
        pytest.param(b"2026-12-01t09:30:00.250000z\n", id="lowercase"),
        pytest.param(b"2026-02-30T09:30:00.250000Z\n", id="no-such-day"),
        pytest.param(b"2026-12-01T24:00:00.000000Z\n", id="hour-24"),
        pytest.param(b"2026-12-01T23:59:60.000000Z\n", id="leap-second"),
        pytest.param(b"0000-12-01T09:30:00.250000Z\n", id="year-zero"),
        pytest.param("2026-12-01T09:30:00.25000٣Z\n".encode(), id="arabic-indic-digit"),
        pytest.param(b"1796977800.25\n", id="seconds"),
        pytest.param(b"\xff\xfe\x00\x01" * 8, id="binary"),
        pytest.param(b"\x00" * 28, id="zeros"),
        pytest.param(b"9" * 4096, id="long"),
    ],
)
def test_a_damaged_file_holds_no_time(tmp_path: Path, text: bytes) -> None:
    """Anything but one stored time reads as none, and the next one replaces it."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: None) is True
    files.lock_file(GROUP).write_bytes(text)
    seen: list[datetime | None] = []

    def admit(stored: datetime | None) -> datetime:
        seen.append(stored)
        return START

    assert files.update(GROUP, admit) is True
    assert seen == [None]
    assert files.lock_file(GROUP).read_bytes() == TEXT


_OFFSETS = st.timedeltas(
    min_value=-timedelta(hours=23, minutes=59),
    max_value=timedelta(hours=23, minutes=59),
)


@given(
    st.datetimes(
        min_value=datetime(2, 1, 1),  # noqa: DTZ001 - a bound of the strategy, which adds the zone
        max_value=datetime(9998, 12, 31),  # noqa: DTZ001 - a bound of the strategy, which adds the zone
        timezones=st.builds(timezone, _OFFSETS),
    )
)
def test_every_aware_time_comes_back_as_its_instant(moment: datetime) -> None:
    """A time in any zone is stored to the microsecond and read back in UTC."""
    with _directory() as directory:
        files = HostLockFiles(directory)
        assert files.update(GROUP, lambda _: moment) is True
        stored = read_back(files)
        assert stored == moment
        assert stored is not None
        assert stored.tzinfo is UTC
        assert len(files.lock_file(GROUP).read_bytes()) == len(TEXT)


@contextmanager
def _directory() -> Generator[Path]:
    # A fresh directory for each example, since `tmp_path` is one for the test.
    with tempfile.TemporaryDirectory() as name:
        yield Path(name) / "locks"


# The lock


def test_a_held_lock_refuses_the_update_at_once(tmp_path: Path) -> None:
    """Another holder's lock makes the update return `False` and change nothing."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    calls: list[datetime | None] = []

    def record(stored: datetime | None) -> datetime:
        calls.append(stored)
        return START + timedelta(seconds=1)

    with held(files.lock_file(GROUP)):
        assert files.update(GROUP, record) is False
        assert files.update(RCSB_API.name, record) is True
    assert calls == [None]
    assert files.lock_file(GROUP).read_bytes() == TEXT
    assert files.update(GROUP, record) is True
    assert calls == [None, START]


def test_the_lock_is_held_while_the_change_runs(tmp_path: Path) -> None:
    """No other open file of the group can take the lock during the change."""
    files = HostLockFiles(tmp_path / "locks")
    free: list[bool] = []

    def look(_: datetime | None) -> datetime:
        free.append(is_free(files.lock_file(GROUP)))
        return START

    assert files.update(GROUP, look) is True
    assert free == [False]
    assert is_free(files.lock_file(GROUP))


def test_a_change_that_raises_leaves_the_file_and_frees_the_lock(
    tmp_path: Path,
) -> None:
    """Its error reaches the caller, and the stored time stays as it was."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True

    def fail(_: datetime | None) -> datetime:
        raise RuntimeError

    with pytest.raises(RuntimeError):
        files.update(GROUP, fail)
    assert files.lock_file(GROUP).read_bytes() == TEXT
    assert is_free(files.lock_file(GROUP))


@pytest.mark.parametrize(
    ("returned", "message"),
    [
        (
            datetime(2026, 12, 1, 9, 30),  # noqa: DTZ001 - the naive time under test
            "a host-lock update must store an aware datetime, not a naive one",
        ),
        (
            "2026-12-01T09:30:00Z",
            "a host-lock update must store a datetime or None, not a str",
        ),
        (
            START.date(),
            "a host-lock update must store a datetime or None, not a date",
        ),
        (
            datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1))),
            "a host-lock update must store a time that lies within UTC's range",
        ),
    ],
)
def test_a_change_must_return_an_aware_time_or_none(
    tmp_path: Path, returned: object, message: str
) -> None:
    """Anything else is misuse, and the file is left as it was."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    with raises_exactly(InternalError, message):
        files.update(GROUP, lambda _: untyped(returned))
    assert files.lock_file(GROUP).read_bytes() == TEXT
    assert is_free(files.lock_file(GROUP))


# The system's failures during an update. A change closes the update's own
# descriptor, so that each call on it after the change fails with `EBADF`. Nothing
# opens a descriptor between that close and the update's own, so the number
# cannot pass to another file meanwhile.


def close_descriptors_of(path: Path) -> None:
    """Close every descriptor of this process that is open on a file.

    Args:
        path: The file, or directory.
    """
    target = path.stat()
    for entry in Path("/dev/fd").iterdir():
        try:
            status = os.fstat(int(entry.name))
        except OSError:
            continue  # The descriptor that listed the entries, closed since.
        if (status.st_dev, status.st_ino) == (target.st_dev, target.st_ino):
            os.close(int(entry.name))


def test_a_failed_write_is_the_locks_error_and_the_cleanup_after_it_is_quiet(
    tmp_path: Path,
) -> None:
    """The unlock and the close that fail after it do not replace the error."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True

    def lose_the_file(_: datetime | None) -> datetime:
        close_descriptors_of(files.lock_file(GROUP))
        return START + timedelta(seconds=1)

    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock file {files.lock_file(GROUP)} cannot be written (EBADF)",
    ):
        files.update(GROUP, lose_the_file)
    assert files.lock_file(GROUP).read_bytes() == TEXT
    assert is_free(files.lock_file(GROUP))


def test_a_change_that_raises_keeps_its_error_when_the_cleanup_fails(
    tmp_path: Path,
) -> None:
    """The change's own error reaches the caller, and no error of the cleanup."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True

    def lose_the_file_and_fail(_: datetime | None) -> datetime:
        close_descriptors_of(files.lock_file(GROUP))
        raise RuntimeError

    with pytest.raises(RuntimeError):
        files.update(GROUP, lose_the_file_and_fail)
    assert files.lock_file(GROUP).read_bytes() == TEXT


def test_a_close_that_fails_after_an_update_is_the_locks_error(
    tmp_path: Path,
) -> None:
    """A failure at the last `close` is the store error, not the system's own."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    later = START + timedelta(seconds=1)

    def lose_the_directory(_: datetime | None) -> datetime:
        close_descriptors_of(files.directory)
        return later

    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {files.directory} cannot be closed (EBADF)",
    ):
        files.update(GROUP, lose_the_directory)
    assert read_back(files) == later


def test_the_threads_of_one_process_are_shut_out_too(tmp_path: Path) -> None:
    """No read and update is split by another thread's, so none is lost."""
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    step = timedelta(milliseconds=25)

    def admit_many() -> None:
        for _ in range(25):
            while not files.update(GROUP, lambda stored: (stored or START) + step):
                time.sleep(0.001)

    threads = [threading.Thread(target=admit_many) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert read_back(files) == START + 200 * step


def test_the_files_and_the_fake_offer_one_interface(tmp_path: Path) -> None:
    """The host-lock files can stand where the tests' in-memory stored time does."""
    implementations: list[StoredTime] = [
        HostLockFiles(tmp_path / "locks"),
        InMemoryStoredTime(),
    ]
    for stored_time in implementations:
        seen: list[datetime | None] = []

        def keep(stored: datetime | None, seen: list[datetime | None] = seen) -> None:
            seen.append(stored)

        assert stored_time.update(GROUP, lambda _: START) is True
        assert stored_time.update(GROUP, keep) is True
        assert stored_time.update(GROUP, keep) is True
        assert seen == [START, None]


# The directory and the files' modes


@pytest.mark.usefixtures("no_umask")
def test_the_directory_and_its_missing_parents_are_the_users_alone(
    tmp_path: Path,
) -> None:
    """Each directory created has mode 0700, and each file mode 0600."""
    state = tmp_path / "state"
    files = HostLockFiles(lock_directory({"XDG_STATE_HOME": str(state)}, "linux", HOME))
    assert files.update(GROUP, lambda _: START) is True
    for directory in (state, state / "provsnap", state / "provsnap" / "host-locks"):
        assert stat.S_IMODE(directory.stat().st_mode) == DIRECTORY_MODE == 0o700
    assert stat.S_IMODE(files.lock_file(GROUP).stat().st_mode) == FILE_MODE == 0o600


@pytest.mark.usefixtures("no_umask")
def test_an_existing_directory_is_used_as_it_is(tmp_path: Path) -> None:
    """A directory of the user's that others can read but not write is kept."""
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o755)
    files = HostLockFiles(directory)
    assert files.update(GROUP, lambda _: START) is True
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    assert files.lock_file(GROUP).read_bytes() == TEXT


def test_a_link_to_the_users_own_directory_is_followed(tmp_path: Path) -> None:
    """Only the files are opened without following a link."""
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (tmp_path / "locks").symlink_to(target)
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(GROUP, lambda _: START) is True
    assert (target / GROUP).read_bytes() == TEXT


# Refusals


def test_a_directory_that_is_not_absolute_is_refused() -> None:
    """Where it lies would depend on the working directory."""
    with raises_exactly(
        HostLockUnusableError,
        "the host-lock directory ada/.local/state/provsnap/host-locks is not an"
        " absolute path",
    ):
        HostLockFiles(lock_directory({}, "linux", Path("ada")))


def test_a_directory_with_a_null_character_is_refused() -> None:
    """No path may hold one, so the error is a typed refusal, not the system's."""
    with raises_exactly(
        HostLockUnusableError,
        "the host-lock directory holds a null character, which no path may",
    ):
        HostLockFiles(lock_directory({"XDG_STATE_HOME": "/st\0ate"}, "linux", HOME))


@pytest.mark.parametrize(
    ("mode", "shown"),
    [
        (0o777, "0777"),
        (0o775, "0775"),
        (0o720, "0720"),
        (0o702, "0702"),
        (0o1777, "1777"),
    ],
)
def test_a_directory_that_others_can_write_is_refused(
    tmp_path: Path, mode: int, shown: str
) -> None:
    """Through its group's permission or everyone's, sticky or not."""
    directory = tmp_path / "locks"
    directory.mkdir()
    directory.chmod(mode)
    files = HostLockFiles(directory)
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {directory} can be written by users other than"
        f" its owner: its mode is {shown}",
    ):
        files.update(GROUP, lambda _: START)
    assert list(directory.iterdir()) == []


def test_a_directory_that_another_user_owns_is_refused() -> None:
    """Whoever owns it could move the stored time, so it is not used."""
    directory = Path("/srv/locks")
    with raises_exactly(
        HostLockUnusableError,
        "the host-lock directory /srv/locks is not the user's own: it belongs to"
        " user 0, and provsnap runs as user 1000",
    ):
        check_lock_directory(directory, status(stat.S_IFDIR | 0o700, 0), user=1000)


def test_an_update_refuses_a_directory_that_is_not_the_users_own(
    tmp_path: Path,
) -> None:
    """The update compares the directory's owner with the user it runs for."""
    directory = tmp_path / "locks"
    owner = os.geteuid()
    files = HostLockFiles(directory, user=owner + 1)
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {directory} is not the user's own: it belongs to"
        f" user {owner}, and provsnap runs as user {owner + 1}",
    ):
        files.update(GROUP, lambda _: START)
    assert list(directory.iterdir()) == []
    assert HostLockFiles(directory, user=owner).update(GROUP, lambda _: START)


def _host(length: int) -> str:
    # A hostname of this many characters, in labels of at most 63.
    labels = ["a" * 63, "b" * 63, "c" * 63]
    return ".".join([*labels, "d" * (length - 3 * 64)])


def test_a_lock_file_name_of_255_bytes_is_used(tmp_path: Path) -> None:
    """The longest name that common disk formats allow is still a file's name."""
    group = POLICIES.group_for(UrlOrigin(_host(250), 8443)).name
    assert len(group) == 255
    files = HostLockFiles(tmp_path / "locks")
    assert files.update(group, lambda _: START) is True
    assert [path.name for path in files.directory.iterdir()] == [group]
    assert read_back(files, group) == START


def test_a_host_too_long_for_a_lock_file_is_refused_before_the_disk(
    tmp_path: Path,
) -> None:
    """A name of 256 bytes is refused before the directory is even created."""
    group = POLICIES.group_for(UrlOrigin(_host(251), 8443)).name
    assert len(group) == 256
    files = HostLockFiles(tmp_path / "locks")
    message = (
        "the host's name is too long for a host-lock file: the file of the group"
        f" {group} would have a name of 256 bytes, and a file's name may have at"
        " most 255"
    )
    with raises_exactly(HostLockUnusableError, message):
        files.update(group, lambda _: START)
    with raises_exactly(HostLockUnusableError, message):
        files.lock_file(group)
    assert not files.directory.exists()


def test_a_directory_is_checked_for_its_kind_owner_and_mode() -> None:
    """The user's own directory passes; anything else that is not one fails."""
    directory = Path("/srv/locks")
    for mode in (0o700, 0o755, 0o500, 0o1700):
        check_lock_directory(directory, status(stat.S_IFDIR | mode, 1000), user=1000)
    with raises_exactly(
        HostLockUnusableError, "the host-lock directory /srv/locks is not a directory"
    ):
        check_lock_directory(directory, status(stat.S_IFREG | 0o700, 1000), user=1000)


def test_a_file_in_the_directorys_place_is_refused(tmp_path: Path) -> None:
    """It cannot be opened as a directory."""
    directory = tmp_path / "locks"
    directory.write_bytes(b"")
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {directory} cannot be opened or created (ENOTDIR)",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)


def test_a_link_to_nowhere_in_the_directorys_place_is_refused(tmp_path: Path) -> None:
    """The link stands where the directory would be created, so none is."""
    directory = tmp_path / "locks"
    directory.symlink_to(tmp_path / "nowhere")
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {directory} cannot be opened or created (ENOENT)",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)
    assert not (tmp_path / "nowhere").exists()


def test_a_directory_that_cannot_be_created_is_refused(tmp_path: Path) -> None:
    """A file where one of its parents would be stops its creation."""
    (tmp_path / "state").write_bytes(b"")
    directory = tmp_path / "state" / "provsnap" / "host-locks"
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock directory {directory} cannot be opened or created (ENOTDIR)",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)


@pytest.mark.parametrize("target", [b"keep", None], ids=["to-a-file", "dangling"])
def test_a_link_in_a_files_place_is_refused(
    tmp_path: Path, target: bytes | None
) -> None:
    """The link is never followed, so what it points at is never read or written."""
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o700)
    pointed = tmp_path / "target"
    if target is not None:
        pointed.write_bytes(target)
    (directory / GROUP).symlink_to(pointed)
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock file {directory / GROUP} is a link, which is never followed",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)
    if target is None:
        assert not pointed.exists()
    else:
        assert pointed.read_bytes() == target


def test_a_fifo_in_a_files_place_is_refused(tmp_path: Path) -> None:
    """It is opened without blocking, and refused because it is no regular file."""
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o700)
    os.mkfifo(directory / GROUP)
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock file {directory / GROUP} is not a regular file",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)


def test_a_directory_in_a_files_place_is_refused(tmp_path: Path) -> None:
    """The system will not open it for writing."""
    directory = tmp_path / "locks"
    (directory / GROUP).mkdir(parents=True)
    directory.chmod(0o700)
    with raises_exactly(
        HostLockUnusableError,
        f"the host-lock file {directory / GROUP} cannot be opened or created (EISDIR)",
    ):
        HostLockFiles(directory).update(GROUP, lambda _: START)


@pytest.mark.parametrize(
    "group",
    [
        "",
        "PubChem",
        "../pubchem",
        "pubchem/x",
        ".hidden",
        "-x",
        "pub chem",
        "pubchem\n",
    ],
)
def test_a_group_name_that_names_no_file_is_misuse(tmp_path: Path, group: str) -> None:
    """The name is checked before the disk is touched."""
    files = HostLockFiles(tmp_path / "locks")
    message = (
        "a limit group's name must be lowercase ASCII letters, digits, dots,"
        " hyphens, and underscores, starting with a letter or a digit, because it"
        " names the group's host-lock file"
    )
    with raises_exactly(InternalError, message):
        files.update(group, lambda _: START)
    with raises_exactly(InternalError, message):
        files.lock_file(group)
    with raises_exactly(InternalError, message):
        files.update(untyped(1), lambda _: START)
    assert not (tmp_path / "locks").exists()
