# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The adapter contract suite, run on the fixture adapter and its shipped data.

The scenario's answers are the files under the fixture's data directory, each
at the fixture's origin followed by the file's path, as the fixture's server
serves a data root. The tests learn the releases and the IDs of each from the
adapter itself, run in a fake context over those answers. So they assume of
the data only its place in the package, two releases or more, and an ID that
the newest release removes. Each selection must then pass the suite with
no violation: every ID of a release, a past `as_of`, and a list of IDs that
holds present, removed, and absent ones, whose answers leave out the removed
and the absent.
"""

import json
import re
from importlib import resources
from importlib.resources.abc import Traversable
from itertools import product

import pytest

from provsnap._core.adapters import check_declarations
from provsnap._core.recipe import NormalizedSource, Release
from provsnap.sources.fixture import FixtureAdapter
from provsnap.testing import FakeContext, Scenario, check_adapter

FIXTURE_HOST = "https://fixtures.provsnap.invalid"
"""The fixture's one origin, under the reserved top-level name `.invalid`."""

DECLARATIONS = check_declarations(FixtureAdapter)


def _files(directory: Traversable, path: str) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for entry in directory.iterdir():
        if entry.is_dir():
            found.update(_files(entry, f"{path}{entry.name}/"))
        else:
            found[f"{path}{entry.name}"] = entry.read_bytes()
    return found


ANSWERS = {
    f"{FIXTURE_HOST}/{path}": data
    for path, data in _files(
        resources.files("provsnap.sources.fixture").joinpath("data"), ""
    ).items()
}
"""Each file of the fixture's data, by the URL at which its server serves it."""


def _source(
    *, as_of: str | None = None, release: str | None = None, ids: list[str] | None
) -> NormalizedSource:
    lines = ['name = "fixture"', 'version = "1"', "[[source]]", 'id = "fixture"']
    if as_of is not None:
        lines.append(f"as_of = {as_of}")
    if release is not None:
        lines.append(f'release = "{release}"')
    if ids is not None:
        lines += ["[source.select]", f"ids = {json.dumps(ids)}"]
    return Scenario.source_from_recipe(FixtureAdapter, "\n".join(lines))


async def _releases() -> tuple[Release, ...]:
    # The release listing, as the fixture adapter reads it. Since the listing
    # comes from the adapter's own `resolve`, the suite's comparison of what
    # `resolve` returns with the listing checks nothing in this file. The toys
    # of `test_adapter_suite.py` witness that rule against a listing of their
    # own, and `tests/unit/sources/test_fixture.py` pins the fixture's listing.
    context = FakeContext(hosts=DECLARATIONS.hosts, answers=ANSWERS)
    resolution = await FixtureAdapter().resolve(context, _source(ids=None))
    assert resolution.releases is not None
    assert len(resolution.releases) >= 2
    return resolution.releases


async def _found(release: Release, releases: tuple[Release, ...]) -> set[str]:
    # The IDs that the records of a whole release answer, as the fixture
    # adapter gives them.
    source = _source(release=release.release, ids=None)
    pin = Scenario(source=source, releases=releases, answers={}).pin
    adapter = FixtureAdapter()
    context = FakeContext(hosts=DECLARATIONS.hosts, answers=ANSWERS)
    plan = await adapter.plan(context, source, pin)
    found: set[str] = set()
    for retrieved in await adapter.fetch(context, plan):
        if retrieved.request is not None and retrieved.request.normalized:
            async for name, batch in adapter.normalize(context, source, retrieved):
                column = DECLARATIONS.record_sets[name].selected_by
                if column is not None:
                    found.update(batch.column(column).to_pylist())
    return found


def test_the_fixture_declares_its_one_origin() -> None:
    """The fixture adapter reaches its origin under `.invalid` and no other."""
    assert DECLARATIONS.id == "fixture"
    assert DECLARATIONS.hosts == (FIXTURE_HOST,)


@pytest.mark.anyio
async def test_the_fixture_passes_the_suite_with_every_id_of_each_release() -> None:
    """Each release, selected whole, gives no violation."""
    releases = await _releases()
    for release in releases:
        source = _source(release=release.release, ids=None)
        scenario = Scenario(source=source, releases=releases, answers=ANSWERS)
        assert await check_adapter(FixtureAdapter, scenario) == []


@pytest.mark.anyio
async def test_the_fixture_passes_the_suite_at_a_past_as_of() -> None:
    """An `as_of` on the first release's date resolves to it, and passes."""
    releases = await _releases()
    first = min(releases, key=lambda release: release.date)
    source = _source(as_of=first.date, ids=None)
    scenario = Scenario(source=source, releases=releases, answers=ANSWERS)
    assert scenario.pin.as_of == first.date
    assert await check_adapter(FixtureAdapter, scenario) == []


@pytest.mark.anyio
async def test_the_fixture_accounts_present_removed_and_absent_ids() -> None:
    """A list of present, removed, and absent IDs leaves none unaccounted.

    At the newest release, the removed IDs are those that a record of an
    earlier release answers and no record of the newest does. The absent one
    is an ID of the fixture's form that no record of any release answers. The
    answers leave out the records of both.
    """
    releases = await _releases()
    newest = max(releases, key=lambda release: (release.date, release.release))
    found = await _found(newest, releases)
    earlier: set[str] = set()
    for release in releases:
        if release != newest:
            earlier |= await _found(release, releases)
    removed = earlier - found
    assert found
    assert removed
    # An ID of the form that the selection accepts, built from the characters
    # of the IDs found, that no record answers.
    assert DECLARATIONS.selection is not None
    pattern = DECLARATIONS.selection.id_pattern or "[^\\s]+"
    alphabet = sorted({*"".join(found)}, reverse=True)
    absent = next(
        token
        for token in map("".join, product(alphabet, repeat=len(min(found))))
        if re.fullmatch(pattern, token) and token not in found | earlier
    )
    requested = sorted({*sorted(found)[:2], *removed, absent})
    scenario = Scenario(
        source=_source(release=newest.release, ids=requested),
        releases=releases,
        answers=ANSWERS,
        omitted={**dict.fromkeys(removed, "removed"), absent: "not_found"},
    )
    assert await check_adapter(FixtureAdapter, scenario) == []
