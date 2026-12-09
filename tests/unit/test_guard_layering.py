# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the layering guard in `tests/_guards/layering.py`.

Each test writes a synthetic `src/provsnap/` tree into `tmp_path` with one
deliberate violation, or none, and runs the guard over it.
"""

import tomllib
from pathlib import Path, PurePosixPath

import pytest

from _guards.layering import (
    BACKENDS,
    CATALOG_MODULE,
    CORE_FORBIDDEN_LIBRARIES,
    FCNTL_MODULES,
    HTTP_LIBRARIES,
    find_fault_server_violations,
    find_layering_violations,
    find_oracle_violations,
)
from _guards.purity import banned_apis
from _guards.syntax import REPOSITORY, Violation
from _guards.synthetic import write_tree


def _violations(tmp_path: Path, files: dict[str, str]) -> list[Violation]:
    return find_layering_violations(write_tree(tmp_path, files))


def _summary(violations: list[Violation]) -> list[tuple[str, int | None, str]]:
    return [(str(v.path), v.line, v.rule) for v in violations]


@pytest.mark.parametrize(
    ("source", "rule"),
    [
        ("import socket", "core-imports-io"),
        ("import sqlite3", "core-imports-io"),
        ("import time as clock", "core-imports-io"),
        ("from time import monotonic", "core-imports-io"),
        ("from random import Random", "core-imports-io"),
        ("import anyio.abc", "core-imports-io"),
        ("from anyio import to_thread", "core-imports-io"),
        ("from provsnap import _net", "core-imports-layer"),
        ("from provsnap._store import blobs", "core-imports-layer"),
        ("import provsnap._engine.runner", "core-imports-layer"),
        ("from provsnap.sources import rcsb", "core-imports-layer"),
        ("from provsnap.export import croissant", "core-imports-layer"),
        ("from provsnap.cli import main", "core-imports-layer"),
        ("from .. import _net", "core-imports-layer"),
        ("from .._engine import runner", "core-imports-layer"),
        ("from ..sources.rcsb import adapter", "core-imports-layer"),
        ("import importlib\nimportlib.import_module('time')", "core-imports-io"),
        (
            "import importlib\nimportlib.import_module('.._net', 'provsnap._core')",
            "core-imports-layer",
        ),
        (
            "from importlib import import_module\nimport_module('provsnap.cli')",
            "core-imports-layer",
        ),
        ("__import__('sqlite3')", "core-imports-io"),
        ("__import__('provsnap', fromlist=['_store'])", "core-imports-layer"),
        ("__import__('_net', globals(), None, (), 2)", "core-imports-layer"),
        ("def later():\n    import socket", "core-imports-io"),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import anyio",
            "core-imports-io",
        ),
    ],
)
def test_a_core_import_of_io_or_a_layer_fails(
    tmp_path: Path, source: str, rule: str
) -> None:
    """Each form of a forbidden import in the core is caught, at its line."""
    violations = _violations(tmp_path, {"src/provsnap/_core/bad.py": source})
    line = len(source.splitlines())
    assert _summary(violations) == [("src/provsnap/_core/bad.py", line, rule)]


# The rules' own lists, written out here, so that a module dropped from the
# guard's list fails a test instead of going unchecked.
CORE_MUST_NOT_IMPORT = [
    *("socket", "ssl", "http.client", "urllib.request"),
    *("httpx2", "httpcore2", "h11", "httpx", "httpcore", "urllib3", "requests"),
    *("aiohttp", "niquests", "pycurl"),
    *("os", "shutil", "tempfile", "glob", "sqlite3"),
    *("anyio", "asyncio", "selectors", "subprocess"),
    *("time", "random", "secrets"),
]
HTTP_LIBRARIES_LISTED = [
    *("httpx2", "httpcore2", "h11", "httpx", "httpcore", "urllib3", "requests"),
    *("aiohttp", "niquests", "pycurl"),
]


def test_the_lists_written_here_match_the_guards() -> None:
    """The written-out lists are the guard's lists, or a subset of them."""
    assert set(CORE_MUST_NOT_IMPORT) <= set(CORE_FORBIDDEN_LIBRARIES)
    assert sorted(HTTP_LIBRARIES_LISTED) == sorted(HTTP_LIBRARIES)


@pytest.mark.parametrize("module", CORE_MUST_NOT_IMPORT)
def test_every_forbidden_library_fails_in_the_core(tmp_path: Path, module: str) -> None:
    """Each module on the core's list fails, network, disk, and clock alike."""
    violations = _violations(tmp_path, {"src/provsnap/_core/x.py": f"import {module}"})
    assert ("src/provsnap/_core/x.py", 1, "core-imports-io") in _summary(violations)


def test_two_forbidden_modules_in_one_statement_fail_separately(
    tmp_path: Path,
) -> None:
    """`import json, socket, time` breaks the rule twice, once per module."""
    violations = _violations(
        tmp_path, {"src/provsnap/_core/__init__.py": "import json, socket, time\n"}
    )
    assert [v.message.split(";")[0] for v in violations] == [
        "imports socket",
        "imports time",
    ]


def test_the_core_list_covers_the_module_entries_of_ruffs_ban_list() -> None:
    """Ruff bans modules only inside the core; this guard follows them out."""
    config = tomllib.loads((REPOSITORY / "ruff.toml").read_text("utf-8"))
    banned = config["lint"]["flake8-tidy-imports"]["banned-api"]
    modules = {name for name in banned if "." not in name}
    assert modules
    assert modules <= set(CORE_FORBIDDEN_LIBRARIES)
    assert set(banned_apis()) == set(banned) - modules


def test_a_core_import_through_another_module_fails(tmp_path: Path) -> None:
    """The core rules follow provsnap's own modules and name the chain."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/_core/hashing.py": "import json\nfrom provsnap import util\n",
            "src/provsnap/util/__init__.py": "from provsnap.util import clock\n",
            "src/provsnap/util/clock.py": "import time\nfrom provsnap import _store\n",
        },
    )
    assert [str(v) for v in violations] == [
        (
            "src/provsnap/_core/hashing.py:2: core-imports-io: imports time"
            " through provsnap.util -> provsnap.util.clock; the pure core must"
            " not use the clock"
        ),
        (
            "src/provsnap/_core/hashing.py:2: core-imports-layer: imports"
            " provsnap._store through provsnap.util -> provsnap.util.clock; the"
            " pure core must not depend on an I/O layer"
        ),
    ]


def test_an_attribute_import_follows_the_module_that_defines_it(
    tmp_path: Path,
) -> None:
    """`from provsnap.util import helper` follows `util` when helper is a name."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/_core/a.py": "from provsnap.util import helper\n",
            "src/provsnap/util.py": "import random\n\nhelper = random.random\n",
        },
    )
    assert _summary(violations) == [("src/provsnap/_core/a.py", 1, "core-imports-io")]


def test_an_intermediate_package_is_followed(tmp_path: Path) -> None:
    """Importing a submodule follows each package between it and `provsnap`."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/util/__init__.py": "import json\n",
            "src/provsnap/util/text/__init__.py": "import time\n",
            "src/provsnap/util/text/words.py": "import json\n",
            "src/provsnap/_core/a.py": "from provsnap.util.text import words\n",
        },
    )
    assert [str(v) for v in violations] == [
        (
            "src/provsnap/_core/a.py:1: core-imports-io: imports time through"
            " provsnap.util.text; the pure core must not use the clock"
        )
    ]


def test_the_top_level_package_is_not_followed(tmp_path: Path) -> None:
    """`provsnap/__init__.py` runs on every import, so it is not followed."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/__init__.py": (
                "def __getattr__(name):\n    from provsnap._engine import lock\n"
            ),
            "src/provsnap/util/text.py": "import json\n",
            "src/provsnap/_core/a.py": "from provsnap.util import text\n",
        },
    )
    assert violations == []


@pytest.mark.parametrize(
    ("helper", "rule", "message"),
    [
        (
            "def read(name):\n    return open(name).read()\n",
            "core-disk-access",
            "whose line 2 calls open(), which reads or writes a file",
        ),
        (
            "from pathlib import Path\n",
            "core-disk-access",
            "whose line 1 imports pathlib.Path, which reaches the file system",
        ),
        (
            "import datetime\nnow = datetime.datetime.now\n",
            "core-banned-api",
            "whose line 2 uses datetime.datetime.now: The pure core reads the time",
        ),
        (
            "from uuid import uuid4\n",
            "core-banned-api",
            "whose line 1 imports uuid.uuid4: The pure core must be deterministic",
        ),
    ],
    ids=["open", "pathlib", "datetime-now", "uuid4"],
)
def test_an_impure_helper_on_the_chain_fails(
    tmp_path: Path, helper: str, rule: str, message: str
) -> None:
    """A helper may not do for the core what the core may not do itself."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/_core/a.py": "from provsnap.util import helpers\n",
            "src/provsnap/util/__init__.py": "",
            "src/provsnap/util/helpers.py": helper,
        },
    )
    assert len(violations) == 1
    assert (violations[0].line, violations[0].rule) == (1, rule)
    assert violations[0].message.startswith(f"reaches provsnap.util.helpers, {message}")


@pytest.mark.parametrize(
    "source",
    [
        "import json\nimport hashlib\nfrom datetime import date",
        "import timeit\nimport randomness",
        "from . import canonical\nfrom .canonical import encode",
        "from provsnap._core import canonical\nimport provsnap._core.dates",
        "from __future__ import annotations",
        "import importlib\nimportlib.import_module('json')",
    ],
)
def test_pure_imports_in_the_core_pass(tmp_path: Path, source: str) -> None:
    """The core itself, pure modules, and look-alike names are allowed."""
    assert _violations(tmp_path, {"src/provsnap/_core/good.py": source}) == []


def test_the_core_rules_apply_only_to_the_core(tmp_path: Path) -> None:
    """The engine and the network layer may use the clock and anyio."""
    files = {
        "src/provsnap/_engine/run.py": (
            "import time\nimport anyio\nfrom provsnap import _store\n"
        ),
        "src/provsnap/_net/limiter.py": "import socket\nimport anyio\n",
    }
    assert _violations(tmp_path, files) == []


@pytest.mark.parametrize("library", HTTP_LIBRARIES_LISTED)
def test_every_http_library_stays_in_the_transport(
    tmp_path: Path, library: str
) -> None:
    """Each HTTP library fails outside the transport and passes inside it."""
    files = {
        "src/provsnap/_net/policy.py": f"import {library}\n",
        "src/provsnap/_net/transport.py": f"import {library}\n",
    }
    assert _summary(_violations(tmp_path, files)) == [
        ("src/provsnap/_net/policy.py", 1, "http-library-outside-transport")
    ]


@pytest.mark.parametrize(
    ("path", "source", "rule"),
    [
        ("_net/policy.py", "import httpx2", "http-library-outside-transport"),
        (
            "_engine/run.py",
            "from httpcore2 import Request",
            "http-library-outside-transport",
        ),
        (
            "__init__.py",
            "import importlib\nimportlib.import_module('h11')",
            "http-library-outside-transport",
        ),
        ("sync.py", "import typer", "typer-outside-cli"),
        ("_engine/run.py", "from typer import Typer", "typer-outside-cli"),
        ("clinic.py", "import typer.testing", "typer-outside-cli"),
    ],
)
def test_the_http_library_and_cli_framework_stay_in_their_modules(
    tmp_path: Path, path: str, source: str, rule: str
) -> None:
    """An HTTP library outside the transport, or typer outside the CLI, fails."""
    full = f"src/provsnap/{path}"
    violations = _violations(tmp_path, {full: source})
    assert _summary(violations) == [(full, len(source.splitlines()), rule)]


def test_the_transport_and_the_cli_may_import_their_libraries(
    tmp_path: Path,
) -> None:
    """The one transport module imports httpx2, and the CLI package imports typer."""
    files = {
        "src/provsnap/_net/transport.py": "import httpx2\n",
        "src/provsnap/cli/__init__.py": "import typer\n",
        "src/provsnap/cli/commands.py": "from typer import Typer\n",
    }
    assert _violations(tmp_path, files) == []


@pytest.mark.parametrize(
    "source",
    [
        "import importlib\nname = 'time'\nimportlib.import_module(name)",
        "__import__(f'{\"ti\"}me')",
        "import importlib\nargs = ['time']\nimportlib.import_module(*args)",
        "import importlib\nimportlib.import_module('.x', package=PACKAGE)",
        "from ... import beyond",
    ],
)
def test_an_import_the_guard_cannot_resolve_fails(tmp_path: Path, source: str) -> None:
    """A computed module name, anywhere in the package, cannot be checked."""
    violations = _violations(tmp_path, {"src/provsnap/_core/x.py": source})
    assert _summary(violations) == [
        ("src/provsnap/_core/x.py", len(source.splitlines()), "unverifiable-import")
    ]


def test_a_violation_names_the_file_the_line_and_the_rule(tmp_path: Path) -> None:
    """The message gives `path:line: rule:` and the reason."""
    violations = _violations(
        tmp_path, {"src/provsnap/_core/bad.py": '"""Doc."""\n\nimport socket\n'}
    )
    assert [str(v) for v in violations] == [
        (
            "src/provsnap/_core/bad.py:3: core-imports-io: imports socket; the"
            " pure core must not use network access"
        ),
    ]
    assert violations[0].path == PurePosixPath("src/provsnap/_core/bad.py")


def test_an_empty_tree_passes(tmp_path: Path) -> None:
    """With no package at all there is nothing to check."""
    assert find_layering_violations(tmp_path) == []


@pytest.mark.parametrize(
    "source",
    [
        "import provsnap",
        "from provsnap._core import canonical",
        "import importlib\nimportlib.import_module('provsnap')",
        "def later():\n    from provsnap import lock",
    ],
)
def test_the_oracle_importing_provsnap_fails(tmp_path: Path, source: str) -> None:
    """The independent verifier may not import provsnap in any form."""
    write_tree(tmp_path, {"tests/oracle/verify.py": source})
    violations = find_oracle_violations(tmp_path)
    assert _summary(violations) == [
        ("tests/oracle/verify.py", len(source.splitlines()), "oracle-imports-provsnap")
    ]


def test_the_oracle_may_use_the_standard_library(tmp_path: Path) -> None:
    """Standard-library and sibling imports in the verifier pass."""
    write_tree(
        tmp_path,
        {
            "tests/oracle/verify.py": "import hashlib\nfrom . import vectors\n",
            "tests/oracle/test_vectors.py": "import pytest\nfrom oracle import x\n",
        },
    )
    assert find_oracle_violations(tmp_path) == []


@pytest.mark.parametrize(
    "source",
    [
        "import asyncio",
        "import asyncio.subprocess",
        "from asyncio import sleep",
        "import trio",
        "from trio import lowlevel",
        "import trio.testing as testing",
        "import importlib\nimportlib.import_module('asyncio')",
        "__import__('trio')",
        "def later():\n    import asyncio",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import trio",
    ],
)
def test_a_backend_import_fails_anywhere_in_the_package(
    tmp_path: Path, source: str
) -> None:
    """No module of the package imports asyncio or trio, in any form."""
    violations = _violations(tmp_path, {"src/provsnap/_net/client.py": source})
    line = len(source.splitlines())
    assert _summary(violations) == [
        ("src/provsnap/_net/client.py", line, "backend-import")
    ]


def test_a_backend_import_names_the_backend_and_the_reason(tmp_path: Path) -> None:
    """The message says which backend and why neither is allowed."""
    violations = _violations(
        tmp_path, {"src/provsnap/_engine/pool.py": "import trio\n"}
    )
    assert [str(v) for v in violations] == [
        (
            "src/provsnap/_engine/pool.py:1: backend-import: imports trio; the same"
            " code runs on asyncio and trio through anyio, so no module of the"
            " package imports either backend"
        )
    ]


def test_a_backend_import_in_the_core_breaks_both_rules(tmp_path: Path) -> None:
    """The core may not import asyncio as I/O, nor as a backend."""
    violations = _violations(tmp_path, {"src/provsnap/_core/x.py": "import asyncio\n"})
    assert _summary(violations) == [
        ("src/provsnap/_core/x.py", 1, "backend-import"),
        ("src/provsnap/_core/x.py", 1, "core-imports-io"),
    ]


def test_anyio_and_look_alike_names_are_not_backends(tmp_path: Path) -> None:
    """The anyio package, and names that only start alike, pass."""
    source = (
        "import anyio\nimport anyio.lowlevel\nfrom anyio import to_thread\n"
        "import asynciolike\nimport triode\n"
    )
    assert _violations(tmp_path, {"src/provsnap/_net/x.py": source}) == []
    assert BACKENDS == ("asyncio", "trio")


def _fault(tmp_path: Path, files: dict[str, str]) -> list[Violation]:
    return find_fault_server_violations(write_tree(tmp_path, files))


_WITNESS = (
    "the fault server is the independent witness of provsnap's network code, so"
    " it must reach its answers without it"
)
_HTTP = (
    "an HTTP library; the fault server speaks HTTP with the standard library"
    " alone, so it shares no parser with the transport it checks"
)
_OTHER = (
    "which is outside the standard library; the fault server uses the standard"
    " library and its own package alone"
)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("import provsnap", f"imports provsnap; {_WITNESS}"),
        ("from provsnap._net import urls", f"imports provsnap._net; {_WITNESS}"),
        (
            "def later():\n    import provsnap._ports",
            f"imports provsnap._ports; {_WITNESS}",
        ),
        ("import httpx2", f"imports httpx2, {_HTTP}"),
        ("from h11 import Response", f"imports h11, {_HTTP}"),
        (
            "import importlib\nimportlib.import_module('httpcore2._sync')",
            f"imports httpcore2, {_HTTP}",
        ),
        ("import anyio", f"imports anyio, {_OTHER}"),
        ("from fakes.clock import FakeClock", f"imports fakes.clock, {_OTHER}"),
    ],
)
def test_the_fault_server_imports_nothing_but_the_standard_library(
    tmp_path: Path, source: str, message: str
) -> None:
    """Neither provsnap, nor an HTTP library, nor any other third-party code."""
    violations = _fault(tmp_path, {"tests/fault/server.py": source})
    line = len(source.splitlines())
    assert [str(v) for v in violations] == [
        f"tests/fault/server.py:{line}: fault-server-imports: {message}"
    ]


def test_a_module_that_the_fault_server_imports_obeys_the_same_rule(
    tmp_path: Path,
) -> None:
    """The rule follows the server's own package, relative imports included."""
    violations = _fault(
        tmp_path,
        {
            "tests/fault/__init__.py": "import json\n",
            "tests/fault/server.py": (
                "from fault.scenarios import Route\nfrom . import codes\n"
            ),
            "tests/fault/scenarios.py": "import gzip\nfrom provsnap import _net\n",
            "tests/fault/codes.py": "import requests\n",
        },
    )
    assert _summary(violations) == [
        ("tests/fault/codes.py", 1, "fault-server-imports"),
        ("tests/fault/scenarios.py", 2, "fault-server-imports"),
    ]


def test_the_fault_server_s_package_is_checked_too(tmp_path: Path) -> None:
    """Importing the server runs its package's `__init__.py`, so it is checked."""
    violations = _fault(
        tmp_path,
        {
            "tests/fault/__init__.py": "import provsnap\n",
            "tests/fault/server.py": "import json\n",
        },
    )
    assert violations == []
    violations = _fault(
        tmp_path,
        {
            "tests/fault/__init__.py": "import provsnap\n",
            "tests/fault/server.py": "from fault import scenarios\n",
            "tests/fault/scenarios.py": "import json\n",
        },
    )
    assert _summary(violations) == [
        ("tests/fault/__init__.py", 1, "fault-server-imports")
    ]


def test_modules_the_fault_server_does_not_import_may_use_provsnap(
    tmp_path: Path,
) -> None:
    """The harness and the fault tests drive provsnap; only the witness may not."""
    violations = _fault(
        tmp_path,
        {
            "tests/fault/server.py": (
                "import socket\nimport ssl\nfrom http import HTTPStatus\n"
                "from fault.scenarios import Route\n"
            ),
            "tests/fault/scenarios.py": "import gzip\nimport zlib\n",
            "tests/fault/harness.py": "import anyio\nfrom provsnap import _ports\n",
            "tests/fault/test_transport_x.py": "import httpx2\n",
        },
    )
    assert violations == []


def test_an_import_the_fault_server_guard_cannot_resolve_fails(tmp_path: Path) -> None:
    """A computed module name in the server cannot be checked."""
    source = "import importlib\nname = 'provsnap'\nimportlib.import_module(name)"
    violations = _fault(tmp_path, {"tests/fault/server.py": source})
    assert _summary(violations) == [("tests/fault/server.py", 3, "unverifiable-import")]


def test_a_tree_without_a_fault_server_passes(tmp_path: Path) -> None:
    """With no server there is nothing to check."""
    assert _fault(tmp_path, {"tests/fault/harness.py": "import provsnap\n"}) == []


# The store's rules.


def test_the_store_s_modules_are_named() -> None:
    """The one module of SQLite, and the three of `fcntl`."""
    assert CATALOG_MODULE == "provsnap._store.catalog"
    assert FCNTL_MODULES == (
        "provsnap._net.hostlock",
        "provsnap._store.disk",
        "provsnap._store.lock",
    )


@pytest.mark.parametrize(
    "source",
    [
        "import sqlite3",
        "import sqlite3.dbapi2",
        "from sqlite3 import Connection",
        "import importlib\nimportlib.import_module('sqlite3')",
        "def later():\n    import sqlite3",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import sqlite3",
    ],
)
@pytest.mark.parametrize(
    "path", ["_store/blobs.py", "_ports.py", "_net/client.py", "_store/__init__.py"]
)
def test_sqlite_stays_in_the_catalog(tmp_path: Path, path: str, source: str) -> None:
    """Any module but the catalog that imports `sqlite3`, in any form, fails."""
    full = f"src/provsnap/{path}"
    violations = _violations(tmp_path, {full: source})
    assert _summary(violations) == [
        (full, len(source.splitlines()), "sqlite-outside-catalog")
    ]
    assert violations[0].message == (
        "imports sqlite3; only provsnap._store.catalog, provsnap._store.sandbox may"
        " import it, so that no SQLite type crosses a port"
    )


def test_the_catalog_may_import_sqlite(tmp_path: Path) -> None:
    """The catalog imports `sqlite3`, and a look-alike name is no SQLite."""
    files = {
        "src/provsnap/_store/catalog.py": "import sqlite3\nfrom sqlite3 import Row\n",
        "src/provsnap/_store/blobs.py": "import sqlite3x\nimport pysqlite3\n",
    }
    assert _violations(tmp_path, files) == []


def test_sqlite_in_the_core_is_the_core_s_breach(tmp_path: Path) -> None:
    """The core's own rule refuses `sqlite3` as disk access, once."""
    violations = _violations(tmp_path, {"src/provsnap/_core/x.py": "import sqlite3\n"})
    assert _summary(violations) == [("src/provsnap/_core/x.py", 1, "core-imports-io")]


@pytest.mark.parametrize(
    "source",
    [
        "import fcntl",
        "from fcntl import flock",
        "import importlib\nimportlib.import_module('fcntl')",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import fcntl",
    ],
)
@pytest.mark.parametrize(
    "path",
    ["_store/files.py", "_store/catalog.py", "_net/client.py", "_engine/pool.py"],
)
def test_fcntl_stays_in_the_lock_modules(
    tmp_path: Path, path: str, source: str
) -> None:
    """Any module but the three that take locks fails when it imports `fcntl`."""
    full = f"src/provsnap/{path}"
    violations = _violations(tmp_path, {full: source})
    assert _summary(violations) == [
        (full, len(source.splitlines()), "fcntl-outside-locks")
    ]
    assert violations[0].message == (
        "imports fcntl; only provsnap._net.hostlock, provsnap._store.disk,"
        " provsnap._store.lock may import it"
    )


def test_the_lock_modules_may_import_fcntl(tmp_path: Path) -> None:
    """The host lock, the store's seam, and the store lock import `fcntl`."""
    files = {
        "src/provsnap/_net/hostlock.py": "import fcntl\n",
        "src/provsnap/_store/disk.py": "import fcntl\n",
        "src/provsnap/_store/lock.py": "from fcntl import LOCK_EX\n",
        "src/provsnap/_store/files.py": "import fcntlx\n",
    }
    assert _violations(tmp_path, files) == []


_NET_STORE = (
    "the network edge imports nothing of the store, which imports the network's"
    " types instead (ADR 0066)"
)


@pytest.mark.parametrize(
    ("source", "reached"),
    [
        ("import provsnap._store", "provsnap._store"),
        ("import provsnap._store.disk", "provsnap._store.disk"),
        ("from provsnap._store import errors", "provsnap._store"),
        ("from provsnap import _store", "provsnap._store"),
        ("from .._store.errors import StoreUnusableError", "provsnap._store.errors"),
        ("from .. import _store", "provsnap._store"),
        (
            "import importlib\nimportlib.import_module('provsnap._store.layout')",
            "provsnap._store.layout",
        ),
        ("def later():\n    from provsnap._store import disk", "provsnap._store"),
        (
            (
                "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n"
                "    import provsnap._store"
            ),
            "provsnap._store",
        ),
        (
            (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n"
                "    import provsnap._store"
            ),
            "provsnap._store",
        ),
    ],
)
def test_the_network_edge_imports_nothing_of_the_store(
    tmp_path: Path, source: str, reached: str
) -> None:
    """Any import of the store that runs, in any form, fails in the network edge."""
    violations = _violations(tmp_path, {"src/provsnap/_net/client.py": source})
    line = len(source.splitlines())
    assert [str(v) for v in violations] == [
        (
            f"src/provsnap/_net/client.py:{line}: net-imports-store: imports"
            f" {reached} at run time; {_NET_STORE}"
        )
    ]


@pytest.mark.parametrize(
    "source",
    [
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from provsnap._store.errors import StoreUnusableError"
        ),
        "import typing\nif typing.TYPE_CHECKING:\n    import provsnap._store.disk",
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    if True:\n        import provsnap._store"
        ),
    ],
)
def test_an_import_of_the_store_for_type_checking_passes(
    tmp_path: Path, source: str
) -> None:
    """An import that only a type checker reads never runs, so it may name it."""
    assert _violations(tmp_path, {"src/provsnap/_net/client.py": source}) == []


def test_the_store_may_import_the_network_edge(tmp_path: Path) -> None:
    """The store imports the network's types; the rule binds the other way only."""
    files = {
        "src/provsnap/_store/blobs.py": "from provsnap._net.download import FileHead\n",
        "src/provsnap/_store/journal.py": "import provsnap._net.events\n",
        "src/provsnap/_net/download.py": "import json\n",
        "src/provsnap/_net/events.py": "import json\n",
    }
    assert _violations(tmp_path, files) == []


def test_the_network_edge_reaches_no_store_through_another_module(
    tmp_path: Path,
) -> None:
    """The rule follows run-time imports through provsnap's other modules."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/_net/body.py": "from provsnap import _ports\n",
            "src/provsnap/_ports.py": "from provsnap.util import paths\n",
            "src/provsnap/util/__init__.py": "",
            "src/provsnap/util/paths.py": "from provsnap._store.layout import ROOT\n",
        },
    )
    assert [str(v) for v in violations] == [
        (
            "src/provsnap/_net/body.py:1: net-imports-store: imports"
            " provsnap._store.layout through provsnap._ports -> provsnap.util.paths"
            f" at run time; {_NET_STORE}"
        )
    ]


def test_a_chain_through_an_import_for_type_checking_passes(tmp_path: Path) -> None:
    """A module on the way that names the store for type checking runs none of it."""
    files = {
        "src/provsnap/_net/body.py": "from provsnap import _ports\n",
        "src/provsnap/_ports.py": (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from provsnap._store.layout import ROOT\n"
            "from provsnap._net import urls\n"
        ),
        "src/provsnap/_net/urls.py": "import re\n",
    }
    assert _violations(tmp_path, files) == []


def test_a_chain_through_the_network_edge_is_reported_where_it_starts(
    tmp_path: Path,
) -> None:
    """A module of the network edge that imports the store is flagged itself, once."""
    violations = _violations(
        tmp_path,
        {
            "src/provsnap/_net/client.py": "from provsnap._net import download\n",
            "src/provsnap/_net/download.py": "import provsnap._store.blobs\n",
        },
    )
    assert _summary(violations) == [
        ("src/provsnap/_net/download.py", 1, "net-imports-store")
    ]


_STORECHECK = (
    "the store checker is the independent witness of the store, so it must reach"
    " its answers without provsnap's code"
)


@pytest.mark.parametrize(
    ("source", "reached"),
    [
        ("import provsnap", "provsnap"),
        ("from provsnap._store import layout", "provsnap._store"),
        ("import provsnap._store.layout as layout", "provsnap._store.layout"),
        (
            "import importlib\nimportlib.import_module('provsnap._core.artifacts')",
            "provsnap._core.artifacts",
        ),
        ("def later():\n    from provsnap import _store", "provsnap"),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import provsnap",
            "provsnap",
        ),
    ],
)
def test_the_store_checker_imports_no_provsnap(
    tmp_path: Path, source: str, reached: str
) -> None:
    """The store checker may not import provsnap in any form."""
    write_tree(tmp_path, {"tests/storecheck/check.py": source})
    assert [str(v) for v in find_oracle_violations(tmp_path)] == [
        (
            f"tests/storecheck/check.py:{len(source.splitlines())}:"
            f" storecheck-imports-provsnap: imports {reached}; {_STORECHECK}"
        )
    ]


def test_the_store_checker_reaches_no_provsnap_through_a_helper(
    tmp_path: Path,
) -> None:
    """The rule follows the modules of `tests/` that the checker runs."""
    write_tree(
        tmp_path,
        {
            "tests/storecheck/__init__.py": "",
            "tests/storecheck/check.py": (
                "from fakes import helper\nfrom storecheck import rows\n"
            ),
            "tests/storecheck/rows.py": "import sqlite3\n",
            "tests/fakes/__init__.py": "import json\n",
            "tests/fakes/helper.py": "from fakes.deeper import thing\n",
            "tests/fakes/deeper.py": "from provsnap._net.download import FileHead\n",
        },
    )
    assert [str(v) for v in find_oracle_violations(tmp_path)] == [
        (
            "tests/storecheck/check.py:1: storecheck-imports-provsnap: imports"
            " provsnap._net.download through fakes.helper -> fakes.deeper;"
            f" {_STORECHECK}"
        )
    ]


def test_a_package_on_the_way_counts(tmp_path: Path) -> None:
    """Importing a helper runs its package's `__init__.py`, which is followed too."""
    write_tree(
        tmp_path,
        {
            "tests/storecheck/check.py": "from fakes import helper\n",
            "tests/fakes/__init__.py": "import provsnap\n",
            "tests/fakes/helper.py": "import json\n",
        },
    )
    assert _summary(find_oracle_violations(tmp_path)) == [
        ("tests/storecheck/check.py", 1, "storecheck-imports-provsnap")
    ]


def test_the_store_checker_may_use_the_standard_library_and_the_verifier(
    tmp_path: Path,
) -> None:
    """The standard library, the blind verifier's decoder, and its own modules pass."""
    write_tree(
        tmp_path,
        {
            "tests/storecheck/__init__.py": "from storecheck import check\n",
            "tests/storecheck/check.py": (
                "import hashlib\nimport sqlite3\nfrom pathlib import Path\n"
                "from oracle.lockv1 import artifacts\nfrom . import rows\n"
            ),
            "tests/storecheck/rows.py": "import json\n",
            "tests/storecheck/test_check.py": (
                "import pytest\nfrom storecheck import check\n"
            ),
            "tests/oracle/lockv1/__init__.py": "",
            "tests/oracle/lockv1/artifacts.py": "import zlib\nfrom . import errors\n",
            "tests/oracle/lockv1/errors.py": "",
        },
    )
    assert find_oracle_violations(tmp_path) == []


def test_an_import_the_store_checker_guard_cannot_resolve_fails(
    tmp_path: Path,
) -> None:
    """A computed module name in the checker cannot be checked."""
    source = "import importlib\nname = 'provsnap'\nimportlib.import_module(name)"
    write_tree(tmp_path, {"tests/storecheck/check.py": source})
    assert _summary(find_oracle_violations(tmp_path)) == [
        ("tests/storecheck/check.py", 3, "unverifiable-import")
    ]


@pytest.mark.parametrize(
    "source",
    [
        "from provsnap import testing",
        "from provsnap.testing import kit",
        "import provsnap.aio",
        "from provsnap.aio import lock",
        "from ..testing import kit",
        "from .. import aio",
    ],
)
def test_the_core_imports_neither_the_test_kit_nor_the_async_api(
    tmp_path: Path, source: str
) -> None:
    """The test kit and the async API are layers above the core."""
    violations = _violations(tmp_path, {"src/provsnap/_core/bad.py": source})
    assert _summary(violations) == [
        ("src/provsnap/_core/bad.py", 1, "core-imports-layer")
    ]


_SOURCES_PASS = {
    "src/provsnap/_ports.py": (
        "from provsnap._net.errors import NetError\n"
        "from provsnap._store.layout import ROOT\n"
        "from provsnap._core.canonical import jcs\n"
    ),
    "src/provsnap/_net/errors.py": "class NetError(Exception): ...\n",
    "src/provsnap/_store/layout.py": "ROOT = 'store'\n",
    "src/provsnap/_core/canonical.py": "def jcs(value): ...\n",
}
"""A ports module that imports the engine's types from where they live."""


@pytest.mark.parametrize(
    ("source", "rules"),
    [
        ("from provsnap._net import client", ["sources-imports-layer"]),
        ("from provsnap import _store", ["sources-imports-layer"]),
        ("import provsnap._engine.runner", ["sources-imports-layer"]),
        ("from provsnap.testing import kit", ["sources-imports-layer"]),
        ("from provsnap.cli import main", ["sources-imports-layer"]),
        ("from ..._engine import runner", ["sources-imports-layer"]),
        ("from ... import _net", ["sources-imports-layer"]),
        (
            "import httpx2",
            ["http-library-outside-transport", "sources-imports-layer"],
        ),
        (
            "from sqlite3 import connect",
            ["sources-imports-layer", "sqlite-outside-catalog"],
        ),
        (
            "def later():\n    from provsnap._store import blobs",
            ["sources-imports-layer"],
        ),
        (
            (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
                "    from provsnap._store.blobs import Blob"
            ),
            ["sources-imports-layer"],
        ),
        (
            "import importlib\nimportlib.import_module('provsnap._engine')",
            ["sources-imports-layer"],
        ),
    ],
)
def test_an_adapter_imports_no_lower_layer(
    tmp_path: Path, source: str, rules: list[str]
) -> None:
    """Each form of a forbidden import in `sources` is caught, at its line."""
    violations = _violations(tmp_path, {"src/provsnap/sources/rcsb/adapter.py": source})
    line = len(source.splitlines())
    assert _summary(violations) == [
        ("src/provsnap/sources/rcsb/adapter.py", line, rule) for rule in rules
    ]


@pytest.mark.parametrize(
    "package", ["src/provsnap/sources/rcsb/adapter.py", "src/provsnap/testing/kit.py"]
)
def test_the_adapters_and_the_test_kit_may_import_the_ports(
    tmp_path: Path, package: str
) -> None:
    """Only direct imports count, so the ports' own imports do not."""
    files = {
        **_SOURCES_PASS,
        package: (
            "from provsnap import _ports\nfrom provsnap._ports import NetError\n"
            "from provsnap._core.canonical import jcs\nimport anyio\n"
        ),
    }
    assert _violations(tmp_path, files) == []


@pytest.mark.parametrize(
    "source",
    [
        "from provsnap._net import client",
        "from provsnap import _store",
        "import provsnap._engine",
        "from provsnap.cli import app",
        "from .._store.blobs import Blob",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import provsnap._net",
    ],
)
def test_the_test_kit_imports_no_lower_layer(tmp_path: Path, source: str) -> None:
    """Each form of a forbidden import in `testing` is caught, at its line."""
    violations = _violations(tmp_path, {"src/provsnap/testing/kit.py": source})
    assert _summary(violations) == [
        (
            "src/provsnap/testing/kit.py",
            len(source.splitlines()),
            "testing-imports-layer",
        )
    ]


def test_the_test_kit_may_import_the_adapters(tmp_path: Path) -> None:
    """The test kit may run an adapter, which is no layer below the engine."""
    files = {
        "src/provsnap/testing/kit.py": "from provsnap.sources import fixture\n",
        "src/provsnap/sources/fixture.py": "from provsnap import _ports\n",
        "src/provsnap/_ports.py": "",
    }
    assert _violations(tmp_path, files) == []


@pytest.mark.parametrize("layer", ["_net", "_store"])
@pytest.mark.parametrize(
    "source",
    [
        "from provsnap._engine import runner",
        "from provsnap.sources import rcsb",
        "import provsnap.testing.kit",
        "from provsnap import cli",
        "from provsnap.aio import lock",
        "from ..aio import lock",
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    import provsnap.sources"
        ),
    ],
)
def test_the_network_edge_and_the_store_import_no_upper_layer(
    tmp_path: Path, layer: str, source: str
) -> None:
    """Each form of an import of a layer above them is caught, at its line."""
    path = f"src/provsnap/{layer}/module.py"
    violations = _violations(tmp_path, {path: source})
    assert _summary(violations) == [
        (path, len(source.splitlines()), "io-imports-upper-layer")
    ]


@pytest.mark.parametrize("entry", ["__init__", "aio"])
@pytest.mark.parametrize(
    ("source", "reached", "also"),
    [
        ("from provsnap._engine import api", "provsnap._engine", []),
        ("import provsnap._engine.api as api", "provsnap._engine.api", []),
        ("from . import _ports", "provsnap", []),
        ("from ._engine.api import lock", "provsnap._engine.api", []),
        ("import pyarrow", "pyarrow", []),
        ("from pyarrow import parquet", "pyarrow", []),
        ("import typer", "typer", ["typer-outside-cli"]),
        ("class Lazy:\n    import pyarrow", "pyarrow", []),
        ("try:\n    import pyarrow\nexcept ImportError:\n    pass", "pyarrow", []),
        (
            "import importlib\nimportlib.import_module('provsnap._engine')",
            "provsnap._engine",
            [],
        ),
        (
            "def later(value=__import__('pyarrow')):\n    return value",
            "pyarrow",
            [],
        ),
    ],
)
def test_an_entry_point_imports_no_engine_when_it_loads(
    tmp_path: Path, entry: str, source: str, reached: str, also: list[str]
) -> None:
    """Each form of an import at load in the entry points is caught, at its line."""
    path = f"src/provsnap/{entry}.py"
    violations = _violations(tmp_path, {path: source})
    line = next(
        number
        for number, text in enumerate(source.splitlines(), start=1)
        if "import" in text and "importlib" not in text.split()[:2]
    )
    module = "provsnap" if entry == "__init__" else "provsnap.aio"
    assert sorted(str(v) for v in violations if v.rule != "typer-outside-cli") == [
        (
            f"{path}:{line}: entry-imports-at-load: imports {reached} when {module}"
            " loads; it imports provsnap, pyarrow, and typer only inside a function"
            " or under `if TYPE_CHECKING:`, so that importing it loads no engine"
        )
    ]
    assert [v.rule for v in violations if v.rule != "entry-imports-at-load"] == also


@pytest.mark.parametrize("entry", ["__init__", "aio"])
def test_an_entry_point_may_import_lazily_or_for_a_type_checker(
    tmp_path: Path, entry: str
) -> None:
    """A function's body and `if TYPE_CHECKING:` do not run when the module loads."""
    source = (
        "from importlib.metadata import version\n"
        "from typing import TYPE_CHECKING\n"
        "import anyio\n"
        "if TYPE_CHECKING:\n"
        "    import pyarrow\n"
        "    from provsnap._engine.api import lock\n"
        "def __getattr__(name):\n"
        "    from provsnap._engine import api\n"
        "    import pyarrow\n"
        "    return getattr(api, name)\n"
        "async def run():\n"
        "    from . import _engine\n"
        "later = lambda: __import__('provsnap.cli')\n"
    )
    assert _violations(tmp_path, {f"src/provsnap/{entry}.py": source}) == []


def test_other_modules_may_import_the_engine_when_they_load(tmp_path: Path) -> None:
    """The entry rule binds the top-level package and the async API alone."""
    files = {
        "src/provsnap/cli/__init__.py": (
            "import typer\nfrom provsnap._engine import api\n"
        ),
        "src/provsnap/sync.py": "import pyarrow\nfrom provsnap._engine import api\n",
    }
    assert _violations(tmp_path, files) == []


_TABLECHECK = (
    "the tables' checker is the independent witness of the record-set tables, so"
    " it must reach its answers without provsnap's code"
)


@pytest.mark.parametrize(
    ("source", "reached"),
    [
        ("import provsnap", "provsnap"),
        ("from provsnap._store import tables", "provsnap._store"),
        ("import provsnap._core.merkle as merkle", "provsnap._core.merkle"),
        (
            "import importlib\nimportlib.import_module('provsnap._store.tables')",
            "provsnap._store.tables",
        ),
        ("def later():\n    from provsnap import _store", "provsnap"),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import provsnap",
            "provsnap",
        ),
    ],
)
def test_the_tables_checker_imports_no_provsnap(
    tmp_path: Path, source: str, reached: str
) -> None:
    """The tables' checker may not import provsnap in any form."""
    write_tree(tmp_path, {"tests/tablecheck/check.py": source})
    assert [str(v) for v in find_oracle_violations(tmp_path)] == [
        (
            f"tests/tablecheck/check.py:{len(source.splitlines())}:"
            f" tablecheck-imports-provsnap: imports {reached}; {_TABLECHECK}"
        )
    ]


def test_the_tables_checker_reaches_no_provsnap_through_a_helper(
    tmp_path: Path,
) -> None:
    """The rule follows the modules of `tests/` that the checker and its tests run."""
    write_tree(
        tmp_path,
        {
            "tests/tablecheck/__init__.py": "",
            "tests/tablecheck/test_check.py": (
                "import pytest\nfrom tablecheck import writer\n"
                "from fakes import helper\n"
            ),
            "tests/tablecheck/writer.py": "import pyarrow\n",
            "tests/fakes/__init__.py": "",
            "tests/fakes/helper.py": (
                "from provsnap._core.records import record_sha256\n"
            ),
        },
    )
    assert [str(v) for v in find_oracle_violations(tmp_path)] == [
        (
            "tests/tablecheck/test_check.py:3: tablecheck-imports-provsnap: imports"
            f" provsnap._core.records through fakes.helper; {_TABLECHECK}"
        )
    ]


def test_the_tables_checker_may_use_pyarrow_and_the_verifier(tmp_path: Path) -> None:
    """Pyarrow, the standard library, the blind verifier, and its own modules pass."""
    write_tree(
        tmp_path,
        {
            "tests/tablecheck/__init__.py": "from .check import check_tables\n",
            "tests/tablecheck/check.py": (
                "import os\nimport pyarrow as pa\nimport pyarrow.parquet as pq\n"
                "from oracle.lockv1 import verify_lock\nfrom .pages import read_pages\n"
            ),
            "tests/tablecheck/pages.py": "import struct\n",
            "tests/tablecheck/test_check.py": (
                "import pytest\nfrom oracle.example import EXAMPLE\n"
                "from tablecheck import check_tables\n"
            ),
            "tests/oracle/__init__.py": "",
            "tests/oracle/example.py": "from oracle.lockv1 import verify_lock\n",
            "tests/oracle/lockv1/__init__.py": "from .verify import verify_lock\n",
            "tests/oracle/lockv1/verify.py": "import json\n",
        },
    )
    assert find_oracle_violations(tmp_path) == []


def test_an_import_the_tables_checker_guard_cannot_resolve_fails(
    tmp_path: Path,
) -> None:
    """A computed module name in the tables' checker cannot be checked."""
    source = "import importlib\nname = 'provsnap'\nimportlib.import_module(name)"
    write_tree(tmp_path, {"tests/tablecheck/check.py": source})
    assert _summary(find_oracle_violations(tmp_path)) == [
        ("tests/tablecheck/check.py", 3, "unverifiable-import")
    ]
