# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests that the three copies of each runtime dependency range agree.

Each runtime dependency appears three times: in `[project].dependencies` of
`pyproject.toml` for pip users, and in `pixi.toml`, once in
`[dependencies]` so that conda-forge supplies it and once in the `min`
feature, which pins it to its floor for the `py312-min` environment. Pixi
does not tie them together: a `min` pin raised above its floor still solves,
and `py312-min` then silently stops testing the floor. The conda-forge and PyPI names
of these packages coincide.
"""

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

_ROOT = Path(__file__).resolve().parents[2]
_PROJECT = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
_PIXI = tomllib.loads((_ROOT / "pixi.toml").read_text(encoding="utf-8"))
_REQUIREMENTS = [Requirement(line) for line in _PROJECT["project"]["dependencies"]]
_NAMES = [requirement.name for requirement in _REQUIREMENTS]


def test_every_runtime_dependency_is_listed_three_times() -> None:
    """The pixi dependencies and the `min` pins name the same packages."""
    assert sorted(_PIXI["dependencies"]) == sorted(_NAMES)
    assert sorted(_PIXI["feature"]["min"]["dependencies"]) == sorted(_NAMES)


@pytest.mark.parametrize("requirement", _REQUIREMENTS, ids=_NAMES)
def test_pixi_range_matches_the_project_range(requirement: Requirement) -> None:
    """The conda-forge range has the same clauses as the PyPI range."""
    pixi_range = SpecifierSet(_PIXI["dependencies"][requirement.name])
    assert pixi_range == requirement.specifier


@pytest.mark.parametrize("requirement", _REQUIREMENTS, ids=_NAMES)
def test_min_pin_is_the_declared_floor(requirement: Requirement) -> None:
    """The `min` pin is the `>=` floor, padded to three components."""
    floors = [c.version for c in requirement.specifier if c.operator == ">="]
    assert len(floors) == 1, f"{requirement.name} needs exactly one >= floor"
    release = Version(floors[0]).release
    padded = ".".join(str(part) for part in (*release, 0, 0)[: max(3, len(release))])
    assert _PIXI["feature"]["min"]["dependencies"][requirement.name] == f"=={padded}"
