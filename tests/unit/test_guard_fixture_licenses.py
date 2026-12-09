# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the fixture-license guard in `tests/_guards/fixture_licenses.py`.

Each test writes a synthetic `REUSE.toml` and fixture tree into
`tmp_path` and runs the guard over it.
"""

from pathlib import Path, PurePosixPath

import pytest

from _guards.fixture_licenses import (
    ALLOWED_LICENSES,
    find_fixture_license_violations,
    fixture_files,
    glob_to_regex,
)
from _guards.synthetic import write_tree

FIXTURE = "tests/contract/fixtures/pubchem/2244.json"


def _reuse_toml(*annotations: tuple[str, str]) -> str:
    tables = "".join(
        f"\n[[annotations]]\npath = {path}\n"
        f'SPDX-FileCopyrightText = "2026 Example"\n'
        f"SPDX-License-Identifier = {license_}\n"
        for path, license_ in annotations
    )
    return f"version = 1\n{tables}"


def _check(tmp_path: Path, files: dict[str, str]) -> list[tuple[str, int | None, str]]:
    write_tree(tmp_path, files)
    return [
        (str(v.path), v.line, v.rule) for v in find_fixture_license_violations(tmp_path)
    ]


def test_a_tree_without_fixtures_passes(tmp_path: Path) -> None:
    """With no fixtures and no `REUSE.toml`, there is nothing to check."""
    write_tree(tmp_path, {"tests/unit/test_x.py": "", "tests/live/README.md": ""})
    assert find_fixture_license_violations(tmp_path) == []


def test_a_non_commercial_fixture_fails(tmp_path: Path) -> None:
    """A fixture that `REUSE.toml` marks CC-BY-NC-4.0 fails, naming the annotation."""
    write_tree(
        tmp_path,
        {
            "REUSE.toml": _reuse_toml((f'"{FIXTURE}"', '"CC-BY-NC-4.0"')),
            FIXTURE: "{}",
        },
    )
    assert [str(v) for v in find_fixture_license_violations(tmp_path)] == [
        (
            f"{FIXTURE}: fixture-license: annotation 1 in REUSE.toml ({FIXTURE})"
            " licenses it as CC-BY-NC-4.0; a fixture must be CC0-1.0 or"
            " LicenseRef-public-domain"
        )
    ]


def test_an_apache_fixture_fails(tmp_path: Path) -> None:
    """Data is never Apache-2.0, though the project's code is."""
    write_tree(
        tmp_path,
        {
            "REUSE.toml": _reuse_toml((f'"{FIXTURE}"', '"Apache-2.0"')),
            FIXTURE: "{}",
        },
    )
    assert [str(v) for v in find_fixture_license_violations(tmp_path)] == [
        (
            f"{FIXTURE}: fixture-license: annotation 1 in REUSE.toml ({FIXTURE})"
            " licenses it as Apache-2.0; a fixture must be CC0-1.0 or"
            " LicenseRef-public-domain"
        )
    ]


def test_an_apache_license_tag_inside_a_fixture_fails(tmp_path: Path) -> None:
    """A fixture that declares Apache-2.0 itself fails under a CC0 annotation."""
    # REUSE-IgnoreStart
    content = "# SPDX-License-Identifier: Apache-2.0\n"
    # REUSE-IgnoreEnd
    files = {
        "REUSE.toml": _reuse_toml(('"tests/contract/fixtures/**"', '"CC0-1.0"')),
        FIXTURE: content,
    }
    assert _check(tmp_path, files) == [(FIXTURE, 1, "fixture-license")]


@pytest.mark.parametrize("license_", sorted(ALLOWED_LICENSES))
def test_an_allowed_license_passes(tmp_path: Path, license_: str) -> None:
    """Each of the two allowed licenses passes."""
    files = {
        "REUSE.toml": _reuse_toml(('"tests/**/fixtures/**"', f'"{license_}"')),
        FIXTURE: "{}",
    }
    assert _check(tmp_path, files) == []


@pytest.mark.parametrize(
    "license_",
    [
        '"CC-BY-4.0"',
        '"LicenseRef-NCBI-public-domain"',
        '"CC0-1.0 OR CC-BY-NC-4.0"',
        '"CC0-1.0 AND MIT"',
        '["CC0-1.0", "CC-BY-SA-4.0"]',
    ],
)
def test_any_other_license_fails(tmp_path: Path, license_: str) -> None:
    """Other licenses, compound expressions, and mixed lists fail."""
    files = {
        "REUSE.toml": _reuse_toml((f'"{FIXTURE}"', license_)),
        FIXTURE: "{}",
    }
    assert _check(tmp_path, files) == [(FIXTURE, None, "fixture-license")]


def test_an_unannotated_fixture_fails(tmp_path: Path) -> None:
    """A fixture that no annotation matches fails."""
    files = {
        "REUSE.toml": _reuse_toml(('"tests/golden/fixtures/*"', '"CC0-1.0"')),
        FIXTURE: "{}",
    }
    assert _check(tmp_path, files) == [(FIXTURE, None, "fixture-not-annotated")]


def test_a_fixture_fails_without_any_reuse_toml(tmp_path: Path) -> None:
    """Without a `REUSE.toml`, every fixture is unannotated."""
    assert _check(tmp_path, {FIXTURE: "{}"}) == [
        (FIXTURE, None, "fixture-not-annotated")
    ]


def test_an_annotation_without_a_license_does_not_count(tmp_path: Path) -> None:
    """An annotation that only names a copyright holder leaves the license open."""
    reuse_toml = (
        f'version = 1\n[[annotations]]\npath = "{FIXTURE}"\n'
        'SPDX-FileCopyrightText = "2026 Example"\n'
    )
    files = {"REUSE.toml": reuse_toml, FIXTURE: "{}"}
    assert _check(tmp_path, files) == [(FIXTURE, None, "fixture-not-annotated")]


def test_every_matching_annotation_must_pass(tmp_path: Path) -> None:
    """A later, narrower annotation cannot hide behind an earlier allowed one."""
    files = {
        "REUSE.toml": _reuse_toml(
            ('"tests/**/fixtures/**"', '"CC0-1.0"'),
            (f'"{FIXTURE}"', '"CC-BY-NC-4.0"'),
        ),
        FIXTURE: "{}",
    }
    assert _check(tmp_path, files) == [(FIXTURE, None, "fixture-license")]


def test_a_license_tag_inside_a_fixture_must_be_allowed(tmp_path: Path) -> None:
    """A fixture's own license tag counts, even if `REUSE.toml` allows it."""
    # REUSE-IgnoreStart
    content = "line one\n# SPDX-License-Identifier: CC-BY-NC-4.0\n"
    allowed = "<!-- SPDX-License-Identifier: CC0-1.0 -->\n"
    # REUSE-IgnoreEnd
    other = "tests/contract/fixtures/allowed.md"
    files = {
        "REUSE.toml": _reuse_toml(('"tests/contract/fixtures/**"', '"CC0-1.0"')),
        FIXTURE: content,
        other: allowed,
    }
    assert _check(tmp_path, files) == [(FIXTURE, 2, "fixture-license")]


def test_a_nested_reuse_toml_fails(tmp_path: Path) -> None:
    """Only the root `REUSE.toml` may annotate files under `tests/`."""
    files = {"tests/contract/REUSE.toml": _reuse_toml()}
    assert _check(tmp_path, files) == [
        ("tests/contract/REUSE.toml", None, "nested-reuse-toml")
    ]


@pytest.mark.parametrize(
    "reuse_toml",
    [
        "version = 1\n[[annotations]\n",
        'version = 1\nannotations = "everything"\n',
        'version = 1\nannotations = ["everything"]\n',
        "version = 1\n[[annotations]]\npath = 3\n",
        'version = 1\n[[annotations]]\npath = "x"\nSPDX-License-Identifier = 3\n',
    ],
    ids=["syntax", "not-an-array", "not-a-table", "bad-path", "bad-license"],
)
def test_a_malformed_reuse_toml_fails(tmp_path: Path, reuse_toml: str) -> None:
    """A `REUSE.toml` that cannot be read reliably fails, with the fixture."""
    files = {"REUSE.toml": reuse_toml, FIXTURE: "{}"}
    assert _check(tmp_path, files) == [
        ("REUSE.toml", None, "reuse-toml-malformed"),
        (FIXTURE, None, "fixture-not-annotated"),
    ]


def test_every_data_file_under_tests_is_a_fixture(tmp_path: Path) -> None:
    """Any file but a Python source or a README counts, wherever it lives."""
    write_tree(
        tmp_path,
        {
            "tests/fixtures/a.json": "",
            "tests/contract/fixtures/deep/b.bin": "",
            "tests/golden/lock-v1/provsnap.lock.json": "",
            "tests/contract/cassettes/rcsb.yaml": "",
            "tests/oracle/vectors.json": "",
            "tests/contract/fixtures/__pycache__/c.pyc": "",
            "tests/contract/test_fixtures.py": "",
            "tests/contract/README.md": "",
            "tests/contract/REUSE.toml": "",
            "fixtures/e.json": "",
        },
    )
    assert fixture_files(tmp_path) == [
        PurePosixPath("tests/contract/cassettes/rcsb.yaml"),
        PurePosixPath("tests/contract/fixtures/deep/b.bin"),
        PurePosixPath("tests/fixtures/a.json"),
        PurePosixPath("tests/golden/lock-v1/provsnap.lock.json"),
        PurePosixPath("tests/oracle/vectors.json"),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "tests/golden/lock-v1/provsnap.lock.json",
        "tests/contract/cassettes/pubchem-2244.yaml",
        "tests/oracle/vectors.json",
        "tests/.gitkeep",
    ],
)
def test_a_data_file_outside_a_fixtures_directory_needs_a_license(
    tmp_path: Path, path: str
) -> None:
    """Golden locks, recorded responses, and vectors are fixtures too."""
    files = {
        "REUSE.toml": _reuse_toml(('"tests/**/fixtures/**"', '"CC0-1.0"')),
        path: "{}",
    }
    assert _check(tmp_path, files) == [(path, None, "fixture-not-annotated")]


def test_an_annotation_over_fixtures_and_sources_fails(tmp_path: Path) -> None:
    """A broad pattern over code and data could relicense third-party data.

    The project's own license for such a pattern also fails the fixture, since
    data is never Apache-2.0.
    """
    files = {
        "REUSE.toml": _reuse_toml(('"tests/**"', '"Apache-2.0"')),
        FIXTURE: "{}",
        "tests/contract/test_pubchem.py": "",
    }
    assert [
        str(v) for v in find_fixture_license_violations(write_tree(tmp_path, files))
    ] == [
        (
            "REUSE.toml: annotation-spans-sources: annotation 1 (tests/**) matches"
            f" the fixture {FIXTURE} and the test source"
            " tests/contract/test_pubchem.py; annotate fixtures with patterns that"
            " match fixtures only"
        ),
        (
            f"{FIXTURE}: fixture-license: annotation 1 in REUSE.toml (tests/**)"
            " licenses it as Apache-2.0; a fixture must be CC0-1.0 or"
            " LicenseRef-public-domain"
        ),
    ]


def test_an_annotation_over_fixtures_and_readmes_fails(tmp_path: Path) -> None:
    """A README is a source too, so a pattern may not cover it with data."""
    files = {
        "REUSE.toml": _reuse_toml(('"tests/golden/**"', '"CC0-1.0"')),
        "tests/golden/lock.json": "{}",
        "tests/golden/README.md": "",
    }
    assert _check(tmp_path, files) == [("REUSE.toml", None, "annotation-spans-sources")]


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("tests/fixtures/a.json", "tests/fixtures/a.json", True),
        ("tests/fixtures/*", "tests/fixtures/a.json", True),
        ("tests/fixtures/*", "tests/fixtures/deep/a.json", False),
        ("tests/fixtures/*.json", "tests/fixtures/a.txt", False),
        ("tests/**", "tests/a/b/c.json", True),
        ("tests/**/fixtures/*", "tests/fixtures/a.json", True),
        ("tests/**/fixtures/*", "tests/x/y/fixtures/a.json", True),
        ("tests/fixtures/\\*.json", "tests/fixtures/*.json", True),
        ("tests/fixtures/\\*.json", "tests/fixtures/a.json", False),
        ("tests/fixtures/a?.json", "tests/fixtures/ab.json", False),
        ("tests/fixtures/[ab].json", "tests/fixtures/a.json", False),
        ("tests/fixtures/[ab].json", "tests/fixtures/[ab].json", True),
    ],
)
def test_reuse_path_patterns(*, pattern: str, path: str, matches: bool) -> None:
    """Patterns follow REUSE: `*` stays in a segment, `**` crosses them."""
    assert (glob_to_regex(pattern).fullmatch(path) is not None) is matches


DATA = "src/provsnap/sources/fixture/data"
"""The built-in fixture source's data."""


def test_the_fixture_sources_data_are_fixtures(tmp_path: Path) -> None:
    """Every file of the fixture source's data but a README is a fixture."""
    write_tree(
        tmp_path,
        {
            f"{DATA}/items.json": "{}",
            f"{DATA}/files/a.cif": "data_a",
            f"{DATA}/README.md": "# Data",
            f"{DATA}/files/README.md": "# Files",
            f"{DATA}/__pycache__/x.pyc": "",
            f"{DATA}/loader.py": "",
            "src/provsnap/sources/fixture/adapter.py": "",
            "src/provsnap/sources/fixture/fixture.json": "{}",
        },
    )
    assert fixture_files(tmp_path) == [
        PurePosixPath(f"{DATA}/files/a.cif"),
        PurePosixPath(f"{DATA}/items.json"),
        PurePosixPath(f"{DATA}/loader.py"),
    ]


def test_data_annotated_cc0_with_a_readme_apart_pass(tmp_path: Path) -> None:
    """Patterns that match the data's fixtures alone, and the README's own, pass."""
    files = {
        "REUSE.toml": _reuse_toml(
            (f'["{DATA}/*.json", "{DATA}/files/*.cif"]', '"CC0-1.0"'),
            (f'"{DATA}/README.md"', '"Apache-2.0"'),
        ),
        f"{DATA}/items.json": "{}",
        f"{DATA}/files/a.cif": "data_a",
        f"{DATA}/README.md": "# Data",
    }
    assert _check(tmp_path, files) == []


def test_unannotated_data_fails(tmp_path: Path) -> None:
    """A file of the data that no annotation covers is reported."""
    files = {
        "REUSE.toml": _reuse_toml((f'"{DATA}/*.json"', '"CC0-1.0"')),
        f"{DATA}/items.json": "{}",
        f"{DATA}/files/a.cif": "data_a",
    }
    assert _check(tmp_path, files) == [
        (f"{DATA}/files/a.cif", None, "fixture-not-annotated")
    ]


def test_apache_data_fails(tmp_path: Path) -> None:
    """The data are never Apache-2.0, by annotation or by a tag in a file."""
    files = {
        "REUSE.toml": _reuse_toml(
            (f'"{DATA}/items.json"', '"Apache-2.0"'),
            (f'"{DATA}/tagged.json"', '"CC0-1.0"'),
        ),
        f"{DATA}/items.json": "{}",
        # REUSE-IgnoreStart
        f"{DATA}/tagged.json": '{"note": "SPDX-License-Identifier: Apache-2.0"}',
        # REUSE-IgnoreEnd
    }
    assert _check(tmp_path, files) == [
        (f"{DATA}/items.json", None, "fixture-license"),
        (f"{DATA}/tagged.json", 1, "fixture-license"),
    ]


def test_an_annotation_of_the_data_that_spans_its_readme_fails(
    tmp_path: Path,
) -> None:
    """A pattern for the data that also matches its README is reported."""
    files = {
        "REUSE.toml": _reuse_toml((f'"{DATA}/**"', '"CC0-1.0"')),
        f"{DATA}/items.json": "{}",
        f"{DATA}/README.md": "# Data",
    }
    assert _check(tmp_path, files) == [("REUSE.toml", None, "annotation-spans-sources")]


def test_a_reuse_toml_in_the_data_fails(tmp_path: Path) -> None:
    """Only the root `REUSE.toml` annotates the fixture source's data."""
    files = {
        "REUSE.toml": _reuse_toml((f'"{DATA}/*.json"', '"CC0-1.0"')),
        f"{DATA}/items.json": "{}",
        f"{DATA}/REUSE.toml": "version = 1\n",
    }
    assert _check(tmp_path, files) == [
        (f"{DATA}/REUSE.toml", None, "nested-reuse-toml")
    ]
