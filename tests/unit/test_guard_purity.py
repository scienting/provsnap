# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the disk-access rule in `tests/_guards/purity.py`.

Each test writes one synthetic core module into `tmp_path` and runs the
guard. The module bans that go with this rule, such as `os` and `shutil`,
belong to the layering guard and are tested beside it.
"""

from pathlib import Path

import pytest

from _guards.purity import RULE, find_disk_access_violations
from _guards.synthetic import write_tree


def _lines(tmp_path: Path, source: str, module: str = "_core/files.py") -> list[int]:
    write_tree(tmp_path, {f"src/provsnap/{module}": source})
    violations = find_disk_access_violations(tmp_path)
    assert all(violation.rule == RULE for violation in violations)
    return [violation.line or 0 for violation in violations]


@pytest.mark.parametrize(
    "source",
    [
        "data = open('lock.json').read()",
        "if ready:\n    data = open(name, 'rb').read()",
        "import io\nstream = io.open(name)",
        "import io\nstream = io.FileIO(name)",
        "import io\nloader = io.open_code",
        "import codecs\nstream = codecs.open(name)",
        "import gzip\nstream = gzip.open(name)",
        "import bz2, lzma\nstream = bz2.open(name)",
        "import tarfile\narchive = tarfile.open(name)",
        "import pyarrow as pa\nfile = pa.memory_map(name)",
        "import pyarrow\nfile = pyarrow.OSFile(name)",
        "import pathlib\nhere = pathlib.Path.cwd()",
        "import pathlib as p\nroot = p.PosixPath('/')",
        "from io import TextIOWrapper",
        "from gzip import open as gunzip",
        "import io\nhelpers = [io]",
    ],
)
def test_reaching_for_the_disk_fails(tmp_path: Path, source: str) -> None:
    """Every route to a file fails, on the line that takes it."""
    assert _lines(tmp_path, source) == [len(source.splitlines())]


def test_importing_the_concrete_path_class_fails(tmp_path: Path) -> None:
    """`from pathlib import Path` fails at the import, not at every use."""
    source = "from pathlib import Path\n\n\ndef here():\n    return Path('.')\n"
    assert _lines(tmp_path, source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "import io\nbuffer = io.BytesIO(b'data')",
        "from io import BytesIO, StringIO",
        "import io\n\n\ndef read(stream: io.BufferedIOBase) -> bytes:\n    return b''",
        "from io import IOBase, RawIOBase, TextIOBase",
        "from pathlib import PurePosixPath\nname = PurePosixPath('a') / 'b'",
        "import pathlib\nname = pathlib.PurePath('a')",
        "import pyarrow as pa\ntable = pa.table({'a': [1]})",
        "def open_lock(text: str) -> str:\n    return text",
    ],
)
def test_in_memory_work_passes(tmp_path: Path, source: str) -> None:
    """In-memory streams, `io` type names, pure paths, and tables pass."""
    assert _lines(tmp_path, source) == []


def test_the_rule_applies_only_to_the_core(tmp_path: Path) -> None:
    """The store and the engine may use files."""
    source = "from pathlib import Path\ndata = open('x').read()\n"
    assert _lines(tmp_path, source, module="_store/blobs.py") == []


def test_a_violation_names_the_file_the_line_and_the_rule(tmp_path: Path) -> None:
    """The message gives `path:line: rule:` and the reason."""
    write_tree(tmp_path, {"src/provsnap/_core/io_.py": "x = 1\ny = open('f')\n"})
    assert [str(v) for v in find_disk_access_violations(tmp_path)] == [
        (
            "src/provsnap/_core/io_.py:2: core-disk-access: calls open(), which"
            " reads or writes a file"
        )
    ]
