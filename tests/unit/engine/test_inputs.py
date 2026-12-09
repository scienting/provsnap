# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for reading what a user hands provsnap, `provsnap._engine.inputs`.

Each form of a file that a recipe could use to reach what the user never
meant to share is refused with its code and exit 2. No message holds a byte
of the file: each target holds a canary, and each test checks the whole
message. A FIFO is made with `os.mkfifo`, a device is `/dev/null`, and a file
over the real cap is sparse, so no test writes 64 MiB.
"""

import contextlib
import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

import anyio
import pytest
from anyio import from_thread
from exact_errors import raises_exactly

from fault.harness import expect
from provsnap._core.errors import (
    InputFileRefusedError,
    InvalidRecipeError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    LockTooLargeError,
    Origin,
    RecipeTooLargeError,
    exit_code,
)
from provsnap._core.reader import MAX_LOCK_SIZE
from provsnap._core.recipe import MAX_RECIPE_SIZE, normalize_recipe
from provsnap._engine.inputs import (
    CHUNK,
    read_lock_file,
    read_recipe,
    read_tree_file,
    user_input,
)

pytestmark = pytest.mark.anyio

CANARY = b"AWS_SECRET_ACCESS_KEY=canary-7f3a9c2e51d84b06\n"
"""A line of a secret, as a file that a recipe should never reach would hold."""

HEAD = 'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\n[source.select]\n'
IDS = b"6OAV 1HHB\n4HHB\n"
WAIT = 5.0
"""The seconds that a test gives a read that must not wait, before freeing it."""


def _recipe(directory: Path, ids_file: str) -> Path:
    path = directory / "recipe.toml"
    path.write_text(f"{HEAD}ids_file = {ids_file!r}\n")
    return path


def _outside(tmp_path: Path) -> Path:
    # A directory beside the recipe's, holding a file of secrets.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ids.txt").write_bytes(CANARY)
    return outside


def _refused(shown: str, reason: str) -> str:
    return f"{shown} is refused: {reason}"


@contextmanager
def _deadline(fifo: Path) -> Generator[None]:
    """Fail, rather than hang, if a read waits for a writer of the FIFO.

    A read that waited would block its worker thread, which no cancellation
    reaches. After `WAIT` seconds, opening the write end of the FIFO frees it, and
    the test fails.

    Args:
        fifo: The path of the FIFO.

    Yields:
        Nothing; the read runs inside.
    """
    freed = threading.Event()

    def free() -> None:
        freed.set()
        # With no reader waiting, the open fails with `ENXIO`.
        with contextlib.suppress(OSError):
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    timer = threading.Timer(WAIT, free)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
        if freed.is_set():
            pytest.fail("the read waited for a writer of the FIFO")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """The recipe's directory, inside the test's own."""
    directory = tmp_path / "home"
    directory.mkdir()
    return directory


async def test_a_recipe_and_the_files_it_names_are_read(home: Path) -> None:
    """A `.` part and two slashes in a row stay in the directory."""
    (home / "ids").mkdir()
    (home / "ids" / "pdb.txt").write_bytes(IDS)
    read = await read_recipe(_recipe(home, "./ids//pdb.txt"))
    assert dict(read.files) == {"./ids//pdb.txt": IDS}
    assert read.recipe.source[0].id == "rcsb"


async def test_a_recipe_that_names_no_file_reads_none(home: Path) -> None:
    """Only the recipe is read."""
    path = home / "recipe.toml"
    path.write_text(f'{HEAD}ids = ["6OAV"]\n')
    assert dict((await read_recipe(path)).files) == {}


@pytest.mark.parametrize(
    ("ids_file", "message"),
    [
        (
            "/etc/passwd",
            (
                "source[0].select.ids_file: '/etc/passwd' is absolute: a path leads"
                " from the recipe's directory to a file in it"
            ),
        ),
        (
            "../outside/ids.txt",
            (
                "source[0].select.ids_file: '../outside/ids.txt' has .. as a part,"
                " which could leave the recipe's directory"
            ),
        ),
    ],
)
async def test_a_path_that_the_core_refuses_keeps_its_code(
    tmp_path: Path, home: Path, ids_file: str, message: str
) -> None:
    """The recipe's own rules refuse it before any file is opened, exit 2."""
    _outside(tmp_path)
    with raises_exactly(InvalidRecipeError, message):
        await read_recipe(_recipe(home, ids_file))


async def test_a_final_link_is_refused(tmp_path: Path, home: Path) -> None:
    """A link to a file outside the directory is never followed."""
    (home / "ids.txt").symlink_to(_outside(tmp_path) / "ids.txt")
    with raises_exactly(
        InputFileRefusedError, _refused("the file 'ids.txt'", "it is a link")
    ):
        await read_recipe(_recipe(home, "ids.txt"))


async def test_an_intermediate_link_is_refused(tmp_path: Path, home: Path) -> None:
    """A link to a directory outside the directory is never followed."""
    (home / "sub").symlink_to(_outside(tmp_path))
    with raises_exactly(
        InputFileRefusedError,
        _refused("the file 'sub/ids.txt'", "its part 'sub' is a link"),
    ):
        await read_recipe(_recipe(home, "sub/ids.txt"))


async def test_an_intermediate_file_is_not_a_directory(home: Path) -> None:
    """A part before the last must be a directory."""
    (home / "sub").write_bytes(CANARY)
    with raises_exactly(
        InputFileRefusedError,
        _refused("the file 'sub/ids.txt'", "its part 'sub' is not a directory"),
    ):
        await read_recipe(_recipe(home, "sub/ids.txt"))


async def test_a_fifo_is_refused_without_waiting(home: Path) -> None:
    """Opening a FIFO with no writer returns at once, and it is not read."""
    os.mkfifo(home / "ids.txt")
    with (
        raises_exactly(
            InputFileRefusedError, _refused("the file 'ids.txt'", "it is a FIFO")
        ),
        _deadline(home / "ids.txt"),
    ):
        await read_recipe(_recipe(home, "ids.txt"))


async def test_a_directory_is_refused(home: Path) -> None:
    """A path whose text names a file can still lead to a directory."""
    (home / "ids").mkdir()
    with raises_exactly(
        InputFileRefusedError, _refused("the file 'ids'", "it is a directory")
    ):
        await read_recipe(_recipe(home, "ids"))


async def test_a_device_is_refused() -> None:
    """`/dev/null` named as the recipe is a device, and never read."""
    with raises_exactly(
        InputFileRefusedError, _refused("the recipe '/dev/null'", "it is a device")
    ):
        await read_recipe(Path("/dev/null"))


async def test_a_file_over_the_cap_is_refused(home: Path) -> None:
    """The file's size is checked before a byte of it is read."""
    (home / "ids.txt").write_bytes(CANARY * 10)
    recipe = _recipe(home, "ids.txt")
    limit = len(CANARY) * 10 - 1
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            "the file 'ids.txt'",
            f"it has {len(CANARY) * 10} bytes, and the cap is {limit}",
        ),
    ):
        await read_recipe(recipe, limit=limit)


async def test_a_file_over_the_real_cap_is_refused(home: Path) -> None:
    """The cap is 64 MiB; a sparse file of one byte more takes no disk."""
    (home / "ids.txt").touch()
    os.truncate(home / "ids.txt", MAX_RECIPE_SIZE + 1)
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            "the file 'ids.txt'",
            f"it has {MAX_RECIPE_SIZE + 1} bytes, and the cap is {MAX_RECIPE_SIZE}",
        ),
    ):
        await read_recipe(_recipe(home, "ids.txt"))


async def test_a_file_that_does_not_exist_is_refused(home: Path) -> None:
    """A missing file is refused as the others are."""
    with raises_exactly(
        InputFileRefusedError, _refused("the file 'ids.txt'", "it does not exist")
    ):
        await read_recipe(_recipe(home, "ids.txt"))


async def test_a_name_that_cannot_be_opened_names_its_error(home: Path) -> None:
    """The error is named by its symbol, never by the system's message."""
    name = "x" * 300
    with raises_exactly(
        InputFileRefusedError,
        _refused(f"the file {name!r}", "it cannot be opened (ENAMETOOLONG)"),
    ):
        await read_recipe(_recipe(home, name))
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            f"the file '{name}/ids.txt'",
            f"its part {name!r} cannot be opened (ENAMETOOLONG)",
        ),
    ):
        await read_recipe(_recipe(home, f"{name}/ids.txt"))


async def test_the_recipe_itself_is_refused_as_a_link(
    tmp_path: Path, home: Path
) -> None:
    """The user's directory is followed, and the recipe's own name is not."""
    target = _recipe(home, "ids.txt")
    link = tmp_path / "link.toml"
    link.symlink_to(target)
    with raises_exactly(
        InputFileRefusedError, _refused(f"the recipe {str(link)!r}", "it is a link")
    ):
        await read_recipe(link)


async def test_a_recipe_in_a_linked_directory_is_read(
    tmp_path: Path, home: Path
) -> None:
    """The user chose the recipe's directory, so a link to it is followed."""
    (home / "ids.txt").write_bytes(IDS)
    _recipe(home, "ids.txt")
    (tmp_path / "linked").symlink_to(home)
    read = await read_recipe(tmp_path / "linked" / "recipe.toml")
    assert dict(read.files) == {"ids.txt": IDS}


async def test_a_recipe_that_does_not_exist_is_refused(home: Path) -> None:
    """Neither a missing recipe nor a missing directory is created or followed."""
    for path in (home / "absent.toml", home / "absent" / "recipe.toml"):
        with raises_exactly(
            InputFileRefusedError,
            _refused(f"the recipe {str(path)!r}", "it does not exist"),
        ):
            await read_recipe(path)


async def test_a_recipe_whose_directory_is_a_file_is_refused(home: Path) -> None:
    """The directory is opened as one."""
    (home / "file").write_bytes(CANARY)
    path = home / "file" / "recipe.toml"
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            f"the recipe {str(path)!r}", "its directory cannot be opened (ENOTDIR)"
        ),
    ):
        await read_recipe(path)


async def test_a_path_with_a_null_character_is_refused(home: Path) -> None:
    """A caller of the API could pass one, which no path holds."""
    for path in (home / "a\x00b" / "recipe.toml", home / "recipe\x00.toml"):
        with raises_exactly(
            InputFileRefusedError,
            _refused(f"the recipe {str(path)!r}", "it holds a null character"),
        ):
            await read_recipe(path)
    lock = home / "snapshot\x00.lock"
    with raises_exactly(
        InputFileRefusedError,
        _refused(f"the lock {str(lock)!r}", "it holds a null character"),
    ):
        await read_lock_file(lock)


async def test_a_path_with_a_lone_surrogate_is_refused(home: Path) -> None:
    """A caller of the API could pass one, which no filename holds."""
    reason = "it holds a character that no filename can hold"
    for path in (home / "a\ud800b" / "recipe.toml", home / "recipe\udfff.toml"):
        with raises_exactly(
            InputFileRefusedError, _refused(f"the recipe {str(path)!r}", reason)
        ):
            await read_recipe(path)
    lock = home / "snapshot\ud800.lock"
    with raises_exactly(
        InputFileRefusedError, _refused(f"the lock {str(lock)!r}", reason)
    ):
        await read_lock_file(lock)


async def test_a_path_with_a_byte_that_is_not_utf_8_is_read(home: Path) -> None:
    """A byte that is not UTF-8 decodes to a surrogate that a filename holds."""
    directory = home / "d\udcff"
    directory.mkdir()
    (directory / "ids.txt").write_bytes(IDS)
    read = await read_recipe(_recipe(directory, "ids.txt"))
    assert read.files == {"ids.txt": IDS}


async def test_a_recipe_path_that_names_a_directory_is_refused() -> None:
    """The root, `.`, and `..` name directories."""
    for path in (Path("/"), Path(), Path("..")):
        with raises_exactly(
            InputFileRefusedError,
            _refused(f"the recipe {str(path)!r}", "it is a directory"),
        ):
            await read_recipe(path)


async def test_a_recipe_over_the_cap_is_too_large(home: Path) -> None:
    """The lock specification's own condition, `recipe.too_large`, exit 2."""
    path = _recipe(home, "ids.txt")
    size = path.stat().st_size
    with raises_exactly(
        RecipeTooLargeError,
        f"the recipe {str(path)!r} has {size} bytes, and the cap is {size - 1}",
    ):
        await read_recipe(path, limit=size - 1)


async def test_a_recipe_that_is_not_utf_8_is_the_users_input(home: Path) -> None:
    """The core's data error carries the user's origin, so it exits 2."""
    path = home / "recipe.toml"
    path.write_bytes(b'name = "r"\nversion = "1"\n' + CANARY[:-1] + b"\xff\n")
    error = await expect(
        InvalidUnicodeError,
        f"the bytes are not well-formed UTF-8 at offset {25 + len(CANARY) - 1}",
        lambda: read_recipe(path),
    )
    assert error.origin is Origin.USER_INPUT
    assert exit_code(error, Origin.USER_INPUT) == 2


async def test_a_canary_line_in_an_id_file_is_never_quoted(home: Path) -> None:
    """The ID file is read whole, and the core names the line, not the text."""
    (home / "pdb_ids.txt").write_bytes(IDS + CANARY)
    read = await read_recipe(_recipe(home, "pdb_ids.txt"))
    with raises_exactly(
        InvalidSelectionIdError,
        "token 1 on line 3 of the ID file 'pdb_ids.txt' is not a PDB ID: four"
        " characters, or pdb_ and eight",
    ):
        normalize_recipe(read.recipe, read.files)


async def test_an_id_file_that_is_not_utf_8_is_the_users_input(home: Path) -> None:
    """`user_input` gives the error of the normalization the user's origin."""
    (home / "pdb_ids.txt").write_bytes(IDS + b"\xff\n")
    read = await read_recipe(_recipe(home, "pdb_ids.txt"))
    caught: list[InvalidUnicodeError] = []
    with raises_exactly(
        InvalidUnicodeError,
        "the ID file 'pdb_ids.txt' is not well-formed UTF-8 at offset 15, on line 3",
    ):
        try:
            with user_input():
                normalize_recipe(read.recipe, read.files)
        except InvalidUnicodeError as error:
            caught.append(error)
            raise
    assert [error.origin for error in caught] == [Origin.USER_INPUT]


async def test_the_repr_of_a_read_recipe_holds_no_byte_of_its_files(
    home: Path,
) -> None:
    """A file that a recipe names could hold a secret, which a `repr` would print."""
    (home / ".env").write_bytes(CANARY)
    read = await read_recipe(_recipe(home, ".env"))
    assert read.files == {".env": CANARY}
    assert "canary" not in repr(read)
    assert repr(read).startswith("RecipeInput(recipe=")


async def test_a_read_stops_between_chunks_once_canceled(home: Path) -> None:
    """The worker thread polls for cancellation before each chunk it reads."""
    lock = home / "snapshot.lock"
    lock.write_bytes(bytes(3 * CHUNK))
    sizes: list[int] = []
    with anyio.CancelScope() as scope:

        def read(handle: int, size: int) -> bytes:
            sizes.append(size)
            from_thread.run_sync(scope.cancel)
            return os.read(handle, size)

        await read_lock_file(lock, read=read)
    assert scope.cancelled_caught
    assert sizes == [CHUNK]


async def test_a_lock_is_read(home: Path) -> None:
    """The lock's bytes are handed on as they are, for the reader to parse."""
    (home / "snapshot.lock").write_bytes(CANARY)
    assert await read_lock_file(home / "snapshot.lock") == CANARY


async def test_a_lock_over_the_cap_is_too_large(home: Path) -> None:
    """`lock.too_large` before anything parses it, at the real cap too."""
    path = home / "snapshot.lock"
    path.write_bytes(CANARY)
    with raises_exactly(
        LockTooLargeError,
        f"the lock {str(path)!r} has {len(CANARY)} bytes, and the cap is 3",
    ):
        await read_lock_file(path, limit=3)
    os.truncate(path, MAX_LOCK_SIZE + 1)
    with raises_exactly(
        LockTooLargeError,
        f"the lock {str(path)!r} has {MAX_LOCK_SIZE + 1} bytes, and the cap is"
        f" {MAX_LOCK_SIZE}",
    ):
        await read_lock_file(path)


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (os.mkfifo, "it is a FIFO"),
        (lambda path: path.mkdir(), "it is a directory"),
        (lambda path: path.symlink_to(path.parent / "real.lock"), "it is a link"),
        (lambda _: None, "it does not exist"),
    ],
    ids=["fifo", "directory", "link", "absent"],
)
async def test_a_lock_that_is_no_regular_file_is_refused(
    home: Path, make: Callable[[Path], object], reason: str
) -> None:
    """Each exits 2 with `input.file_refused`, before anything parses it."""
    (home / "real.lock").write_bytes(CANARY)
    path = home / "snapshot.lock"
    make(path)
    with (
        raises_exactly(
            InputFileRefusedError, _refused(f"the lock {str(path)!r}", reason)
        ),
        _deadline(path),
    ):
        await read_lock_file(path)


async def test_a_lock_that_is_a_device_is_refused() -> None:
    """`/dev/null` is never read."""
    with raises_exactly(
        InputFileRefusedError, _refused("the lock '/dev/null'", "it is a device")
    ):
        await read_lock_file(Path("/dev/null"))


async def test_a_tree_file_is_read_or_absent(tmp_path: Path) -> None:
    """A path with no file is `None`, whichever part is missing or is a file."""
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b.json").write_bytes(IDS)
    assert await read_tree_file(tmp_path, "a/b.json") == IDS
    assert await read_tree_file(tmp_path, "a/c.json") is None
    assert await read_tree_file(tmp_path, "c/b.json") is None
    assert await read_tree_file(tmp_path, "a/b.json/c") is None


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/etc/passwd", "it is absolute, so it does not lead from its directory"),
        ("a/../../x", "it has .. as a part, which could leave its directory"),
        ("a\x00b", "it holds a null character"),
        ("a\ud800b", "it holds a character that no filename can hold"),
        ("", "it ends in a directory"),
        ("a/", "it ends in a directory"),
        ("a/.", "it ends in a directory"),
    ],
)
async def test_a_tree_path_that_could_leave_the_root_is_refused(
    tmp_path: Path, path: str, reason: str
) -> None:
    """Nothing is opened for a path whose text is refused."""
    (tmp_path / "a").mkdir()
    with raises_exactly(
        InputFileRefusedError, _refused(f"the file {path!r} of the data tree", reason)
    ):
        await read_tree_file(tmp_path, path)


async def test_a_tree_that_cannot_be_opened_is_refused(tmp_path: Path) -> None:
    """A root that does not exist is no tree."""
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            "the file 'a.json' of the data tree",
            "its tree cannot be opened (ENOENT)",
        ),
    ):
        await read_tree_file(tmp_path / "absent", "a.json")


async def test_a_device_in_a_tree_is_refused() -> None:
    """A tree's device is refused as a recipe's is."""
    with raises_exactly(
        InputFileRefusedError,
        _refused("the file 'null' of the data tree", "it is a device"),
    ):
        await read_tree_file(Path("/dev"), "null")


async def test_a_file_that_holds_more_than_it_reports_is_cut_at_the_cap() -> None:
    """A file of `/proc` reports no size, and the read stops past the cap."""
    with raises_exactly(
        InputFileRefusedError,
        _refused(
            "the file 'status' of the data tree",
            "it has more than 10 bytes, and the cap is 10",
        ),
    ):
        await read_tree_file(Path("/proc/self"), "status", limit=10)
