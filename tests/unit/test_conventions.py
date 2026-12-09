# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The repository's structural rules, checked over the real tree.

Each guard lives in `tests/_guards/`, where its module states its rules and
limits, and has self-tests beside this file that show it rejects a deliberate
violation. While `src/provsnap/` holds little code, most guards pass
trivially; each starts to bind as the modules it governs appear.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from _guards.anyio_arguments import find_anyio_argument_violations
from _guards.citations import find_citation_violations
from _guards.fixture_licenses import find_fixture_license_violations
from _guards.inline_code import find_inline_code_violations
from _guards.layering import (
    find_fault_server_violations,
    find_layering_violations,
    find_oracle_violations,
)
from _guards.parquet import find_parquet_violations
from _guards.prose import find_prose_violations, markdown_files
from _guards.purity import find_disk_access_violations
from _guards.syntax import PACKAGE_DIR, Violation, load_sources
from _guards.unicode_tables import find_unicode_table_violations

ROOT = Path(__file__).resolve().parents[2]

GUARDS: dict[str, Callable[[Path], list[Violation]]] = {
    "layering": find_layering_violations,
    "oracle-independence": find_oracle_violations,
    "fault-server": find_fault_server_violations,
    "disk-access": find_disk_access_violations,
    "anyio-arguments": find_anyio_argument_violations,
    "unicode-tables": find_unicode_table_violations,
    "fixture-licenses": find_fixture_license_violations,
    "prose": find_prose_violations,
    "inline-code": find_inline_code_violations,
    "citations": find_citation_violations,
    "parquet": find_parquet_violations,
}


def test_the_ast_guards_read_every_package_module() -> None:
    """The guards see each Python file in the package, so a pass is not vacuous."""
    scanned = {str(source.path) for source in load_sources(ROOT)}
    on_disk = {
        path.relative_to(ROOT).as_posix() for path in (ROOT / PACKAGE_DIR).rglob("*.py")
    }
    assert f"{PACKAGE_DIR}/__init__.py" in scanned
    assert scanned == on_disk


def test_the_prose_guard_reads_every_tracked_markdown_file() -> None:
    """The prose guard sees the repository's Markdown, so a pass is not vacuous."""
    scanned = {str(path) for path in markdown_files(ROOT)}
    assert {"README.md", "CHANGELOG.md", "docs/spec/lock-v1.md"} <= scanned
    assert len(scanned) > 20


@pytest.mark.parametrize("guard", GUARDS.values(), ids=GUARDS.keys())
def test_the_repository_complies(guard: Callable[[Path], list[Violation]]) -> None:
    """The real tree breaks none of the guard's rules."""
    violations = guard(ROOT)
    assert not violations, "\n".join(str(violation) for violation in violations)
