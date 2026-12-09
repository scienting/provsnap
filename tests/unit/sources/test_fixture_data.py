# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the fixture's shipped data, its README, and their licenses.

The data agree with themselves: each listed release has its index and its
items file, whose IDs and sizes the index declares, and no note is for a
removed ID. Each data file is `CC0-1.0` in `REUSE.toml` under patterns that
cannot match the README beside it, which is `Apache-2.0`, as the
fixture-license guard reads the annotations.
"""

import gzip
import json
import tomllib
from pathlib import Path, PurePosixPath

from unit.sources.fake_context import DATA, shipped_answers

from _guards.fixture_licenses import ALLOWED_LICENSES, glob_to_regex
from provsnap.sources.fixture.adapter import (
    LISTING_URL,
    NOTES_URL,
    ORIGIN,
    index_url,
    items_url,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PurePosixPath("src/provsnap/sources/fixture/data")
README = DATA_DIR / "README.md"
REGISTRY = PurePosixPath("src/provsnap/licenses/registry.toml")


def _annotations() -> list[tuple[list[str], str]]:
    # Each annotation's patterns and license, in the order of `REUSE.toml`.
    document = tomllib.loads((ROOT / "REUSE.toml").read_text(encoding="utf-8"))
    return [
        (list(entry["path"]), entry["SPDX-License-Identifier"])
        for entry in document["annotations"]
    ]


def _matches(patterns: list[str], path: PurePosixPath) -> bool:
    return any(glob_to_regex(pattern).fullmatch(str(path)) for pattern in patterns)


def _licenses(path: PurePosixPath) -> list[str]:
    return [
        license_ for patterns, license_ in _annotations() if _matches(patterns, path)
    ]


def _data_files() -> list[PurePosixPath]:
    return sorted(
        DATA_DIR / entry.name for entry in DATA.iterdir() if entry.name != "README.md"
    )


def test_the_data_directory_holds_the_files_of_each_release() -> None:
    """The listing, the notes, and an index and an items file for each release."""
    listing = json.loads(shipped_answers()[LISTING_URL])
    releases = [entry["release"] for entry in listing["releases"]]
    assert len(releases) >= 2
    expected = {LISTING_URL, NOTES_URL}
    for release in releases:
        expected |= {index_url(release), items_url(release)}
    assert set(shipped_answers()) == expected
    assert {path.name for path in _data_files()} == {
        url.removeprefix(f"{ORIGIN}/") for url in expected
    }


def test_each_index_declares_its_items_and_sizes() -> None:
    """The items file holds the index's IDs, and has the declared sizes."""
    answers = shipped_answers()
    listing = json.loads(answers[LISTING_URL])
    every_removed: set[str] = set()
    for entry in listing["releases"]:
        index = json.loads(answers[index_url(entry["release"])])
        packed = answers[items_url(entry["release"])]
        content = gzip.decompress(packed)
        ids = [json.loads(line)["id"] for line in content.splitlines()]
        assert sorted(ids) == sorted(index["ids"]) == index["ids"]
        assert index["items"] == {"size": len(packed), "unpacked": len(content)}
        assert index["removed"]
        every_removed |= set(index["removed"])
    newest = json.loads(answers[index_url(listing["releases"][-1]["release"])])
    notes = [note["id"] for note in json.loads(answers[NOTES_URL])["notes"]]
    assert set(notes) <= set(newest["ids"])
    assert not set(notes) & every_removed


def test_the_items_files_are_reproducible_gzip() -> None:
    """No modification time and no filename, so only the content sets the bytes."""
    for url, data in shipped_answers().items():
        if url.endswith(".gz"):
            flags, mtime = data[3], data[4:8]
            assert data[:3] == b"\x1f\x8b\x08"
            assert flags == 0
            assert mtime == bytes(4)


def test_each_data_file_is_dedicated_to_the_public_domain() -> None:
    """Every annotation that matches a data file names `CC0-1.0`, and one does."""
    for path in [*_data_files(), REGISTRY]:
        licenses = _licenses(path)
        assert licenses, path
        assert set(licenses) <= ALLOWED_LICENSES, path
        assert licenses[-1] == "CC0-1.0", path


def test_the_readme_is_documentation_under_the_code_license() -> None:
    """The README is `Apache-2.0`, and no annotation spans it and a data file."""
    assert _licenses(README) == ["Apache-2.0"]
    for patterns, _ in _annotations():
        if _matches(patterns, README):
            assert not any(_matches(patterns, path) for path in _data_files())


def test_the_exit_criterion_data_are_annotated_without_its_sources() -> None:
    """The recipe and the ID file under `tests/exit/` are data, its Python is not."""
    for name in ("recipe.toml", "ids.txt"):
        assert _licenses(PurePosixPath("tests/exit") / name) == ["CC0-1.0"]
    for name in ("test_exit.py", "other.toml", "other.txt"):
        assert _licenses(PurePosixPath("tests/exit") / name) == []
    assert _licenses(PurePosixPath("tests/exit/README.md")) == ["Apache-2.0"]


def test_no_reuse_file_is_nested_in_the_data_directory() -> None:
    """Only the root `REUSE.toml` annotates the data."""
    assert not list((ROOT / str(DATA_DIR)).rglob("REUSE.toml"))


def test_the_readme_states_the_license_and_describes_each_file() -> None:
    """The dedication, and each kind of file that the data directory holds."""
    text = DATA.joinpath("README.md").read_text(encoding="utf-8")
    assert "to the public domain under the CC0 1.0 Universal" in text
    for name in (
        "`releases.json`",
        "`index-<release>.json`",
        "`items-<release>.jsonl.gz`",
        "`notes.json`",
    ):
        assert name in text
