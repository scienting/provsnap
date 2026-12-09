# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The golden lock gives the committed IDs, through provsnap and the verifier alike.

This is the replay criterion of "Determinism" in the lock specification
(`docs/spec/lock-v1.md`) and of ADR 0029: recorded inputs give byte-identical
`content` in every test environment, so every environment must reproduce
`golden-ids.json`. The independent verifier builds the same lock from the same
fixtures without provsnap, as a second check that the committed IDs are the ones
lock-v1 gives, not merely the ones provsnap gives. `pixi run golden-ids`
compares the environments with each other directly.
"""

import ast
import json
import sys
from pathlib import Path

import pytest
from golden.builder import GOLDEN_IDS, build, compare
from golden.oracle_ids import build as oracle_build

from oracle.lockv1 import read_lock as oracle_read_lock
from provsnap._core.reader import read_lock

BUILDER = Path(__file__).resolve().parent / "builder.py"
ORACLE_BUILDER = Path(__file__).resolve().parent / "oracle_ids.py"
GOLDEN_V1_LOCK = Path(__file__).resolve().parent / "fixtures" / "golden-v1.lock"


def written(result: dict[str, str]) -> str:
    """Write a result as an environment does, with its own versions.

    Args:
        result: The result.

    Returns:
        The file's text. The versions differ from file to file in practice,
        and the comparison ignores them.
    """
    versions = {"python": "3.12.0", "pyarrow": str(len(result["content"]) % 7)}
    return json.dumps({"result": result, "versions": versions})


@pytest.fixture(scope="module")
def built() -> dict[str, str]:
    """Build the golden lock through provsnap, once for the module.

    Returns:
        Both IDs and both canonical sections.
    """
    return build().report()


def test_provsnap_reproduces_the_golden_ids(built: dict[str, str]) -> None:
    """The fixtures give the committed snapshot and licensing IDs."""
    expected = json.loads(GOLDEN_IDS.read_text(encoding="utf-8"))
    assert {key: built[key] for key in ("snapshot_id", "licensing_id")} == expected


def test_the_verifier_builds_the_same_lock(built: dict[str, str]) -> None:
    """The verifier gives the same content, licensing, and IDs, byte for byte."""
    assert oracle_build() == built


def test_permanent_golden_v1_lock_is_accepted_by_reader_and_oracle() -> None:
    """The committed `golden-v1.lock` passes both readers and matches golden IDs."""
    raw = GOLDEN_V1_LOCK.read_bytes()
    expected = json.loads(GOLDEN_IDS.read_text(encoding="utf-8"))
    parsed = read_lock(raw)
    assert parsed.snapshot_id == expected["snapshot_id"]
    assert parsed.licensing_id == expected["licensing_id"]
    oracle_doc = oracle_read_lock(raw)
    assert oracle_doc["snapshot_id"] == expected["snapshot_id"]
    assert oracle_doc["licensing_id"] == expected["licensing_id"]


def imported_packages(path: Path) -> set[str]:
    """List the top-level packages that a module imports.

    Args:
        path: The module's file.

    Returns:
        The first part of every imported name.
    """
    imported = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(str(node.module).split(".")[0])
    return imported


def test_the_second_builder_imports_nothing_of_provsnap() -> None:
    """The verifier's builder imports only the verifier and the standard library."""
    imported = imported_packages(ORACLE_BUILDER)
    assert imported == {"collections", "json", "oracle", "pathlib", "re", "typing"}


def test_the_first_builder_imports_nothing_of_the_verifier() -> None:
    """The first builder imports only provsnap and the standard library."""
    imported = imported_packages(BUILDER)
    assert "oracle" not in imported
    assert imported <= {"provsnap", *sys.stdlib_module_names}


def test_the_comparison_passes_equal_results(
    tmp_path: Path, built: dict[str, str]
) -> None:
    """Results that are the same bytes, with the committed IDs, pass."""
    for environment in ("py312", "py315"):
        (tmp_path / f"{environment}.json").write_text(written(built))
    assert compare(tmp_path, ("py312", "py315")) == []


@pytest.mark.parametrize("member", ["content", "licensing", "snapshot_id"])
def test_the_comparison_fails_on_any_difference(
    tmp_path: Path, built: dict[str, str], member: str
) -> None:
    """One environment whose content, licensing, or IDs differ fails the comparison."""
    (tmp_path / "py312.json").write_text(written(built))
    changed = built | {member: built[member].replace("0", "1", 1)}
    (tmp_path / "py315.json").write_text(written(changed))
    problems = compare(tmp_path, ("py312", "py315"))
    assert any(problem.startswith("py315:") for problem in problems)


def test_the_comparison_fails_without_an_environment(
    tmp_path: Path, built: dict[str, str]
) -> None:
    """An environment that wrote no result fails the comparison."""
    (tmp_path / "py312.json").write_text(written(built))
    assert compare(tmp_path, ("py312", "py312-min")) == ["py312-min: wrote no result"]


def test_the_comparison_needs_an_environment(tmp_path: Path) -> None:
    """A comparison of no environment fails, since it would show nothing."""
    assert compare(tmp_path, ()) == ["no environment to compare was named"]
