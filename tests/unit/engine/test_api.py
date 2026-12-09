# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the public API, `provsnap`, `provsnap.aio`, and `_engine/api.py`.

The public forms read their settings from the process's environment, so
each test that runs one points `HOME`, `XDG_STATE_HOME`, and
`PROVSNAP_HOME` at directories of its own, and drops every other setting of
provsnap's. A child process shows what importing the package loads.
"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from exact_errors import raises_exactly

import provsnap
import provsnap.aio
from fault.server import environment_with_paths
from provsnap._core.errors import (
    InputFileRefusedError,
    IntegrityError,
    InternalError,
    UsageError,
)
from provsnap._engine import api
from provsnap._engine.bridge import run_blocking
from provsnap._engine.groups import GROUP_MESSAGE
from provsnap._net.errors import SyncCallInEventLoopError
from provsnap.cli import commands
from provsnap.cli.app import run
from provsnap.cli.output import Printer

ROOT = Path(__file__).resolve().parents[3]
"""The repository's root."""

CHILD_SECONDS = 60
"""How long a child may run before the test fails; no child should come near."""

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

PLUGIN = "provsnap_test_api_plugin"
"""The module of a plugin that importing provsnap must not import."""

LOADED = """\
import sys

import provsnap
import provsnap.aio

dir(provsnap)
dir(provsnap.aio)
assert provsnap.__version__
watched = ("pyarrow", "typer", "provsnap._engine", "provsnap.cli", {plugin!r})
print(sorted(
    name
    for name in sys.modules
    if any(name == one or name.startswith(one + ".") for one in watched)
))
"""
"""What the child runs: import both modules, and print what they loaded."""


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory with the recipe, in an environment of the test's own."""
    for variable in list(os.environ):
        if variable.startswith("PROVSNAP_"):
            monkeypatch.delenv(variable)
    for variable, name in [
        ("HOME", "home"),
        ("XDG_STATE_HOME", "state"),
        ("PROVSNAP_HOME", "store"),
    ]:
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(variable, str(directory))
    directory = tmp_path / "work"
    directory.mkdir()
    (directory / "ids.txt").write_text(IDS, encoding="utf-8")
    (directory / "recipe.toml").write_text(RECIPE, encoding="utf-8")
    return directory


def _cli(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = run(args, printer=Printer(out, err), environ=dict(os.environ))
    return status, out.getvalue(), err.getvalue()


def test_importing_provsnap_loads_no_engine_and_no_plugin(tmp_path: Path) -> None:
    """Neither pyarrow, typer, the engine, the CLI, nor an installed plugin."""
    site = tmp_path / "site"
    site.mkdir()
    (site / f"{PLUGIN}.py").write_text(
        "raise RuntimeError('imported')\n", encoding="utf-8"
    )
    info = site / f"{PLUGIN}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: api-plugin\nVersion: 1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[provsnap.sources]\ndemo = {PLUGIN}:Adapter\n", encoding="utf-8"
    )
    # The command is this interpreter running the fixed code above.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", LOADED.format(plugin=PLUGIN)],
        env=environment_with_paths(ROOT / "src", site),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_SECONDS,
        check=False,
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == "[]\n"


@pytest.mark.anyio
async def test_both_forms_give_the_cli_s_id(work: Path) -> None:
    """The CLI, `provsnap.aio.lock`, and `provsnap.lock` lock to one ID.

    The synchronous form runs from the test's own event loop, which is not
    one of provsnap's, so it works there (ADR 0009).
    """
    status, out, err = _cli(
        ["lock", str(work / "recipe.toml"), "--output", str(work / "cli.lock")]
    )
    assert status == 0, err
    expected = out.splitlines()[0].removeprefix("snapshot ")
    awaited = await provsnap.aio.lock(work / "recipe.toml", output=work / "aio.lock")
    waited = provsnap.lock(str(work / "recipe.toml"), output=str(work / "sync.lock"))
    assert awaited.snapshot_id == waited.snapshot_id == expected
    assert (awaited.output, waited.output) == (work / "aio.lock", work / "sync.lock")
    assert awaited.verdict == "ok"
    report = await provsnap.aio.verify(work / "aio.lock", expect_id=expected)
    assert report.ok
    assert provsnap.verify(work / "sync.lock").snapshot_id == expected


@pytest.mark.anyio
async def test_each_form_raises_one_error(work: Path) -> None:
    """A recipe or lock that does not exist: the input's error, never a group."""
    recipe, lock = work / "missing.toml", work / "missing.lock"
    no_recipe = f"the recipe '{recipe}' is refused: it does not exist"
    no_lock = f"the lock '{lock}' is refused: it does not exist"
    with raises_exactly(InputFileRefusedError, no_recipe):
        await provsnap.aio.lock(recipe)
    with raises_exactly(InputFileRefusedError, no_recipe):
        provsnap.lock(recipe)
    with raises_exactly(InputFileRefusedError, no_lock):
        await provsnap.aio.verify(lock)
    with raises_exactly(InputFileRefusedError, no_lock):
        provsnap.verify(lock)


def test_a_failed_verify_carries_its_report(work: Path) -> None:
    """The store is gone: `verify.absent`, with the report as an attribute."""
    result = provsnap.lock(work / "recipe.toml", output=work / "snapshot.lock")
    store = Path(os.environ["PROVSNAP_HOME"])
    for table in (store / "tables").iterdir():
        for path in table.iterdir():
            path.unlink()
        table.rmdir()
    with pytest.raises(provsnap.ProvsnapError) as caught:
        provsnap.verify(work / "snapshot.lock")
    assert caught.value.code == "verify.absent"
    report = api.report_of(caught.value)
    assert report is not None
    assert report.snapshot_id == result.snapshot_id
    assert not report.ok


@pytest.mark.parametrize("form", ["lock", "verify"])
def test_the_sync_form_on_provsnap_s_own_loop_is_refused(work: Path, form: str) -> None:
    """`api.sync_call_in_event_loop`, which points to the async form."""
    call = getattr(provsnap, form)

    async def inside() -> None:
        call(work / "recipe.toml")

    with raises_exactly(
        SyncCallInEventLoopError,
        "a synchronous call cannot run on one of provsnap's own event-loop"
        " threads; await the same call from provsnap.aio instead",
    ):
        run_blocking(inside)


@pytest.mark.anyio
async def test_one_of_gives_the_first_ranked_error_of_a_group() -> None:
    """A group of an integrity error and a usage error: the integrity error."""

    async def both() -> None:
        await anyio.lowlevel.checkpoint()
        failures = [UsageError("a bad flag"), IntegrityError("the bytes differ")]
        raise BaseExceptionGroup(GROUP_MESSAGE, failures)

    with raises_exactly(IntegrityError, "the bytes differ"):
        await api.one_of(both)


@pytest.mark.anyio
async def test_one_of_passes_one_error_and_a_value_through() -> None:
    """A lone error is raised as it is; a value is returned."""

    async def fails() -> None:
        msg = "broken"
        raise InternalError(msg)

    async def gives() -> int:
        return 7

    with raises_exactly(InternalError, "broken"):
        await api.one_of(fails)
    assert await api.one_of(gives) == 7


def test_the_lock_command_prints_its_result_in_json(work: Path) -> None:
    """The snapshot ID, the output, the verdict, and the notice of the contact."""
    status, out, err = _cli(
        ["lock", "--json", str(work / "recipe.toml"), "--output", str(work / "a.lock")]
    )
    assert status == 0
    shown = json.loads(out)
    assert shown["result"] == {
        "snapshot_id": shown["result"]["snapshot_id"],
        "output": str(work / "a.lock"),
        "verdict": "ok",
        "reason_codes": [],
        "healed": [],
    }
    assert len(shown["notices"]) == 1
    assert err == ""


@pytest.mark.parametrize(
    "value", ["fixtures.provsnap.invalid", "=4", "https://example.org=x", "h=-1"]
)
def test_a_ceiling_flag_that_is_not_host_and_count_is_a_usage_error(
    work: Path, value: str
) -> None:
    """Exit 2, with the flag's form, and no store."""
    status, _, err = _cli(["lock", str(work / "recipe.toml"), "--max-requests", value])
    assert status == 2
    assert "each --max-requests is HOST=COUNT, with COUNT in decimal digits" in err
    assert not any(Path(os.environ["PROVSNAP_HOME"]).iterdir())


def test_a_ceiling_flag_for_a_host_of_no_adapter_is_a_usage_error(work: Path) -> None:
    """Exit 2, naming the host."""
    status, _, err = _cli(
        [
            "lock",
            str(work / "recipe.toml"),
            "--max-requests",
            "https://example.org=4",
        ]
    )
    assert status == 2
    assert "https://example.org" in err


def test_a_ceiling_flag_is_applied(work: Path) -> None:
    """A ceiling of 3 for the fixture's host refuses its plans: exit 2."""
    status, _, err = _cli(
        [
            "lock",
            str(work / "recipe.toml"),
            "--max-requests",
            "https://fixtures.provsnap.invalid=3",
            "--max-bytes",
            "1000000",
        ]
    )
    assert status == 2
    assert "plan.over_ceiling" in err


def test_the_lock_lines_name_the_reason_codes_and_each_healed_blob() -> None:
    """Text and JSON, from a result of the test's own."""
    result = api.LockResult(
        snapshot_id=f"sha256:{'a' * 64}",
        output=Path("out.lock"),
        verdict="review",
        reason_codes=("share_alike", "unverified"),
        healed=(
            api.HealedBlob(
                url="https://example.org/a.gz", raw_sha256=f"sha256:{'b' * 64}"
            ),
        ),
        notices=(),
    )
    assert commands.lock_lines(result) == [
        f"snapshot sha256:{'a' * 64}",
        "written out.lock",
        "verdict review (share_alike, unverified)",
        f"healed sha256:{'b' * 64} https://example.org/a.gz",
    ]
    assert commands.lock_data(result) == {
        "snapshot_id": f"sha256:{'a' * 64}",
        "output": "out.lock",
        "verdict": "review",
        "reason_codes": ["share_alike", "unverified"],
        "healed": [
            {"url": "https://example.org/a.gz", "raw_sha256": f"sha256:{'b' * 64}"}
        ],
    }


def test_a_mismatched_item_shows_its_code() -> None:
    """The item's line ends with the code of its failure."""
    report = api.VerifyReport(
        snapshot_id=f"sha256:{'a' * 64}",
        store=Path("/store"),
        items=(
            api.VerifiedItem(
                kind=api.ItemKind.TABLE,
                name="fixture.items",
                digest=f"sha256:{'c' * 64}",
                status=api.ItemStatus.MISMATCH,
                code="table.page_checksum",
            ),
        ),
    )
    assert commands.report_lines(report)[2:] == [
        f"mismatch table sha256:{'c' * 64} fixture.items (table.page_checksum)"
    ]
