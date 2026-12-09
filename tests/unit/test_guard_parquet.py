# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the Parquet read guard in `tests/_guards/parquet.py`.

Each test writes a synthetic tree into `tmp_path` with one deliberate
violation, or none, and runs the guard over it. `test_conventions.py` runs
the guard over the repository.
"""

from pathlib import Path

import pytest

from _guards.parquet import (
    FILE_OUTSIDE_TABLES,
    FORBIDDEN_API,
    READ_MODE,
    find_parquet_violations,
)
from _guards.syntax import Violation
from _guards.synthetic import write_tree

TEST_FILE = "tests/unit/test_reader.py"
TABLES = "src/provsnap/_store/tables.py"
HEAD = "import pyarrow.parquet as pq\n"
OPEN = "pq.ParquetFile(source, pre_buffer=False, page_checksum_verification=True)"
"""A `ParquetFile` in the one read mode."""


def _violations(tmp_path: Path, files: dict[str, str]) -> list[Violation]:
    return find_parquet_violations(write_tree(tmp_path, files))


def _summary(violations: list[Violation]) -> list[tuple[str, int | None, str]]:
    return [(str(v.path), v.line, v.rule) for v in violations]


@pytest.mark.parametrize(
    "source",
    [
        (
            f"{HEAD}def read(source):\n    parquet = {OPEN}\n"
            "    for batch in parquet.iter_batches(batch_size=10, use_threads=False):\n"
            "        yield batch\n"
        ),
        (
            f"{HEAD}def read(source):\n    with {OPEN} as parquet:\n"
            "        return parquet.metadata, parquet.schema_arrow\n"
        ),
        (
            f"{HEAD}def read(source):\n"
            f"    return list({OPEN}.iter_batches(10, None, None, False))\n"
        ),
        (
            "from pyarrow.parquet import ParquetFile\ndef read(source):\n"
            "    return ParquetFile(source, page_checksum_verification=True,"
            " pre_buffer=False)\n"
        ),
        (
            f"{HEAD}import pyarrow as pa\ndef write(table, path):\n"
            "    pq.write_table(table, path, compression='zstd')\n"
        ),
        "def read_table(path):\n    return path\nread_table('x')\n",
        "def read(path):\n    with open(path) as file:\n        return file.read()\n",
        f"{HEAD}def read(source):\n    parquet = {OPEN}\n    return source.read()\n",
        (
            f"{HEAD}def size(parquet: pq.ParquetFile) -> int:\n"
            "    return parquet.metadata.num_rows\n"
        ),
    ],
    ids=[
        "batches",
        "metadata",
        "positional",
        "imported-name",
        "write",
        "own-read-table",
        "file-read",
        "other-read",
        "annotation",
    ],
)
def test_the_one_read_mode_passes(tmp_path: Path, source: str) -> None:
    """A `ParquetFile` in the one mode, read in batches without threads, passes."""
    assert _violations(tmp_path, {TEST_FILE: source, TABLES: source}) == []


@pytest.mark.parametrize(
    ("source", "line"),
    [
        (f"{HEAD}pq.read_table('x')", 2),
        (f"{HEAD}reader = pq.read_table", 2),
        ("from pyarrow.parquet import read_table\n\nread_table('x')", 3),
        ("from pyarrow.parquet import read_table as load\nload('x')", 2),
        ("import pyarrow.parquet\npyarrow.parquet.read_table('x')", 2),
        ("import pyarrow\npyarrow.parquet.read_table('x')", 2),
        (f"{HEAD}pq.core.read_table('x')", 2),
        ("from pyarrow.parquet.core import read_table\nread_table('x')", 2),
        (f"{HEAD}pq.read_pandas('x')", 2),
        (f"{HEAD}pq.ParquetDataset('x')", 2),
        (f"{HEAD}pq.ParquetReader()", 2),
        (f"{HEAD}pq.read_metadata('x')", 2),
        (f"{HEAD}pq.read_schema('x')", 2),
    ],
    ids=[
        "read-table",
        "reference",
        "from-import",
        "alias",
        "full-name",
        "package-attribute",
        "submodule",
        "submodule-import",
        "read-pandas",
        "dataset",
        "reader",
        "read-metadata",
        "read-schema",
    ],
)
def test_a_read_outside_the_one_mode_fails(
    tmp_path: Path, source: str, line: int
) -> None:
    """Each reader in `pyarrow.parquet` but `ParquetFile` is refused where used."""
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert _summary(violations) == [(TEST_FILE, line, FORBIDDEN_API)]
    assert "which reads outside the one read mode" in violations[0].message


@pytest.mark.parametrize(
    "source",
    [
        "import pyarrow.dataset as ds",
        "import pyarrow.dataset",
        "from pyarrow import dataset",
        "from pyarrow.dataset import dataset",
        "import importlib\nimportlib.import_module('pyarrow.dataset')",
    ],
)
def test_an_import_of_the_dataset_module_fails(tmp_path: Path, source: str) -> None:
    """`pyarrow.dataset` is refused in every form of import."""
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert _summary(violations) == [
        (TEST_FILE, len(source.splitlines()), FORBIDDEN_API)
    ]
    assert violations[0].message.startswith("imports pyarrow.dataset; ")


@pytest.mark.parametrize(
    "source",
    [
        "def read(parquet):\n    parquet.scan_contents()",
        "def read(parquet):\n    parquet.read_row_group(0, use_threads=False)",
        "def read(parquet):\n    parquet.read_row_groups([0], use_threads=False)",
        "def read(parquet):\n    parquet.read_pandas()",
        f"{HEAD}def read(source):\n    {OPEN}.read(use_threads=False)",
        (
            f"{HEAD}def read(source):\n    parquet = {OPEN}\n"
            "    return parquet.read(use_threads=False)"
        ),
        (
            f"{HEAD}def read(source):\n    with {OPEN} as parquet:\n"
            "        return parquet.read()"
        ),
        f"{HEAD}def read(parquet: pq.ParquetFile):\n    return parquet.read()",
        f"{HEAD}def read(parquet: 'pq.ParquetFile'):\n    return parquet.read()",
        f"{HEAD}def read(parquet: pq.ParquetFile | None):\n    return parquet.read()",
        (
            f"{HEAD}class Reader:\n    def __init__(self, source):\n"
            f"        self._file = {OPEN}\n    def rows(self):\n"
            "        return self._file.read(None, False)"
        ),
        (
            f"{HEAD}def read(source):\n    parquet: pq.ParquetFile = {OPEN}\n"
            "    return parquet.read()"
        ),
        (
            f"{HEAD}def read(source):\n    if (parquet := {OPEN}):\n"
            "        return parquet.read()"
        ),
        (
            f"{HEAD}from dataclasses import dataclass\n@dataclass\nclass Table:\n"
            "    parquet: pq.ParquetFile\n    def rows(self):\n"
            "        return self.parquet.read(use_threads=False)"
        ),
        (
            f"{HEAD}class Table:\n    parquet = {OPEN}\n    def rows(self):\n"
            "        return self.parquet.read()"
        ),
        f"{HEAD}def read(source):\n    return {OPEN}.reader.read_all()",
        (f"{HEAD}def read(source):\n    parquet = {OPEN}\n    return parquet.reader"),
        (
            f"{HEAD}from dataclasses import dataclass\n@dataclass\nclass Table:\n"
            "    parquet: 'pq.ParquetFile'\n    def rows(self):\n"
            "        return self.parquet.reader.read_column(0)"
        ),
    ],
    ids=[
        "scan-contents",
        "read-row-group",
        "read-row-groups",
        "read-pandas-method",
        "chained-read",
        "assigned",
        "with",
        "parameter",
        "quoted-parameter",
        "optional-parameter",
        "attribute",
        "annotated-assignment",
        "walrus",
        "dataclass-field",
        "class-attribute",
        "reader",
        "reader-of-a-name",
        "reader-of-a-field",
    ],
)
def test_a_read_of_rows_other_than_in_batches_fails(
    tmp_path: Path, source: str
) -> None:
    """Rows are read through `iter_batches` alone, whatever the other read passes."""
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert _summary(violations) == [
        (TEST_FILE, len(source.splitlines()), FORBIDDEN_API)
    ]
    assert "which reads rows outside the one read mode" in violations[0].message


_COMPILED_USE = (
    "uses pyarrow._parquet, which reads outside the one read mode; use"
    " ParquetFile(source, pre_buffer=False, page_checksum_verification=True), its"
    " metadata and schema_arrow, and iter_batches(..., use_threads=False)"
)
_COMPILED_IMPORT = (
    "imports pyarrow._parquet; use"
    " ParquetFile(source, pre_buffer=False, page_checksum_verification=True), its"
    " metadata and schema_arrow, and iter_batches(..., use_threads=False)"
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import pyarrow._parquet", [(1, _COMPILED_IMPORT)]),
        ("from pyarrow._parquet import ParquetReader", [(1, _COMPILED_IMPORT)]),
        ("from pyarrow import _parquet", [(1, _COMPILED_IMPORT)]),
        (
            "import importlib\nimportlib.import_module('pyarrow._parquet')",
            [(2, _COMPILED_IMPORT)],
        ),
        ("import pyarrow\npyarrow._parquet.ParquetReader()", [(2, _COMPILED_USE)]),
        (
            "import pyarrow._parquet as compiled\ncompiled.ParquetReader()",
            [(1, _COMPILED_IMPORT), (2, _COMPILED_USE)],
        ),
    ],
    ids=["import", "from-import", "from-package", "importlib", "use", "alias"],
)
def test_the_compiled_parquet_module_fails(
    tmp_path: Path, source: str, expected: list[tuple[int, str]]
) -> None:
    """`pyarrow._parquet`, whose reader reads with threads, is refused in any form."""
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert [(v.line, v.rule, v.message) for v in violations] == [
        (line, FORBIDDEN_API, message) for line, message in expected
    ]


@pytest.mark.parametrize(
    ("arguments", "missing"),
    [
        ("source", "pre_buffer=False and page_checksum_verification=True"),
        ("source, pre_buffer=False", "page_checksum_verification=True"),
        ("source, page_checksum_verification=True", "pre_buffer=False"),
        (
            "source, pre_buffer=True, page_checksum_verification=True",
            "pre_buffer=False",
        ),
        (
            "source, pre_buffer=0, page_checksum_verification=1",
            "pre_buffer=False and page_checksum_verification=True",
        ),
        (
            "source, pre_buffer=False, page_checksum_verification=VERIFY",
            "page_checksum_verification=True",
        ),
        (
            "source, **options",
            "pre_buffer=False and page_checksum_verification=True",
        ),
        (
            "source, pre_buffer=False, page_checksum_verification=True, **options",
            "pre_buffer=False and page_checksum_verification=True",
        ),
    ],
    ids=[
        "none",
        "no-checksums",
        "no-pre-buffer",
        "pre-buffer",
        "not-literal",
        "name",
        "unpacked",
        "unpacked-beside",
    ],
)
def test_a_parquet_file_outside_the_one_mode_fails(
    tmp_path: Path, arguments: str, missing: str
) -> None:
    """Every `ParquetFile` passes both keyword arguments of the one mode, literally."""
    source = f"{HEAD}def open_table(source, options):\n    pq.ParquetFile({arguments})"
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert _summary(violations) == [(TEST_FILE, 3, READ_MODE)]
    assert violations[0].message.startswith(f"calls ParquetFile without {missing}; ")


@pytest.mark.parametrize(
    "call",
    [
        "parquet.iter_batches()",
        "parquet.iter_batches(batch_size=10)",
        "parquet.iter_batches(use_threads=True)",
        "parquet.iter_batches(10, None, None, True)",
        "parquet.iter_batches(10, None, None)",
        "parquet.iter_batches(use_threads=threads)",
        "parquet.iter_batches(**options)",
        "parquet.iter_batches(*arguments, use_threads=False)",
    ],
)
def test_batches_read_with_threads_fail(tmp_path: Path, call: str) -> None:
    """Every `iter_batches` passes `use_threads=False`, by keyword or in its place."""
    source = f"def read(parquet, threads, options, arguments):\n    {call}"
    violations = _violations(tmp_path, {TEST_FILE: source})
    assert _summary(violations) == [(TEST_FILE, 2, READ_MODE)]
    assert violations[0].message.startswith(
        "calls iter_batches without use_threads=False; "
    )


def test_the_product_calls_parquet_file_in_the_table_store_alone(
    tmp_path: Path,
) -> None:
    """In `src/`, a `ParquetFile` in the one mode still fails outside the tables."""
    source = f"{HEAD}def read(source):\n    return {OPEN}\n"
    files = {
        "src/provsnap/_engine/verify.py": source,
        TABLES: source,
        TEST_FILE: source,
        "src/provsnap/_store/types.py": f"{HEAD}FILE: type[pq.ParquetFile]\n",
    }
    violations = _violations(tmp_path, files)
    assert _summary(violations) == [
        ("src/provsnap/_engine/verify.py", 3, FILE_OUTSIDE_TABLES)
    ]
    assert violations[0].message == (
        "calls ParquetFile outside src/provsnap/_store/tables.py, the one module of"
        " the product that reads Parquet"
    )


def test_both_trees_are_read_and_every_violation_reported(tmp_path: Path) -> None:
    """The guard reads `src/` and `tests/`, and reports each violation in order."""
    files = {
        TABLES: f"{HEAD}pq.read_table('x')\npq.ParquetFile('x')\n",
        "tests/tablecheck/check.py": "import pyarrow.dataset\n",
        "docs/example.py": f"{HEAD}pq.read_table('x')\n",
    }
    assert _summary(_violations(tmp_path, files)) == [
        ("src/provsnap/_store/tables.py", 2, FORBIDDEN_API),
        ("src/provsnap/_store/tables.py", 3, READ_MODE),
        ("tests/tablecheck/check.py", 1, FORBIDDEN_API),
    ]
