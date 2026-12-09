# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The layering guard: which code may import which modules.

Rules checked over every file in `src/provsnap/`:

- `core-imports-layer`: the pure core, `provsnap._core`, imports nothing
  from `provsnap._net`, `_store`, `_engine`, `sources`, `export`, `cli`,
  `testing`, or `aio`.
- `core-imports-io`: the pure core imports none of the modules in
  `CORE_FORBIDDEN_LIBRARIES`: those for the network (`socket`, `ssl`,
  `http.client`, `urllib.request`, and every HTTP library below), the disk
  (`os`, `shutil`, `tempfile`, `glob`, `sqlite3`, and a few more),
  concurrency and processes (`anyio`, `asyncio`, `selectors`,
  `subprocess`), the clock (`time`), and randomness (`random`,
  `secrets`).
- `http-library-outside-transport`: only `provsnap._net.transport`
  imports an HTTP library: `httpx2`, `httpcore2`, `h11`, `httpx`,
  `httpcore`, `urllib3`, `requests`, `aiohttp`, `niquests`, or
  `pycurl`.
- `typer-outside-cli`: only `provsnap.cli` and its submodules import typer.
- `backend-import`: no module imports `asyncio` or `trio`, because the
  same code runs on both through anyio (ADR 0009).
- `sqlite-outside-catalog`: only `provsnap._store.catalog` imports
  `sqlite3`, so that no SQLite type crosses a port (ADR 0008). In the core,
  `core-imports-io` refuses it instead.
- `fcntl-outside-locks`: only `provsnap._net.hostlock`,
  `provsnap._store.disk`, and `provsnap._store.lock` import `fcntl`.
- `net-imports-store`: no module of `provsnap._net` imports anything of
  `provsnap._store` at run time, directly or through provsnap's other
  modules, so that the network edge stays free of the store (ADR 0066). An
  import under `if TYPE_CHECKING:` does not run, so it does not count.
- `sources-imports-layer`: no module of `provsnap.sources`, the adapters,
  imports anything of `provsnap._net`, `_store`, `_engine`, `testing`, or
  `cli`, or `httpx2` or `sqlite3`; an adapter reaches the engine's types
  through `provsnap._ports`.
- `testing-imports-layer`: no module of `provsnap.testing`, the test kit
  for adapters, imports anything of `provsnap._net`, `_store`, `_engine`,
  or `cli`.
- `io-imports-upper-layer`: no module of `provsnap._net` or
  `provsnap._store` imports anything of `provsnap._engine`, `sources`,
  `testing`, `cli`, or `aio`, the layers above them.
- `entry-imports-at-load`: `provsnap/__init__.py` and `provsnap/aio.py`
  import nothing of provsnap, relative imports included, and neither
  pyarrow nor typer, when they load: only inside a function, such as a
  module's `__getattr__`, or under `if TYPE_CHECKING:`, so that importing
  provsnap loads no engine.
- `unverifiable-import`: every import names its module literally, so that
  the rules above can be checked.

`sources-imports-layer`, `testing-imports-layer`, `io-imports-upper-layer`,
and `entry-imports-at-load` count each module's own import statements, those
under `if TYPE_CHECKING:` included for the first three, and do not follow
them into other modules. So `provsnap._ports`, which an adapter and the test
kit import for the engine's types, may import those types from where they
live.

Rules checked over every file in `tests/oracle/`, `tests/storecheck/`, and
`tests/tablecheck/`, the independent witnesses of the lock, of the store,
and of the record-set tables:

- `oracle-imports-provsnap`: the independent verifier never imports
  provsnap, so that it cannot share a mistake with the code it checks.
- `storecheck-imports-provsnap`: the store checker never imports provsnap,
  directly or through another module of `tests/`, so that it cannot share
  a mistake with the store it checks.
- `tablecheck-imports-provsnap`: the tables' checker never imports
  provsnap, directly or through another module of `tests/`, so that it
  cannot share a mistake with the table store it checks.
- `unverifiable-import`, as above.

Rules checked over the fault server, `tests/fault/server.py`, and over each
module of `tests/fault/` that it imports, directly or through another:

- `fault-server-imports`: each imports the standard library and such
  modules alone, so never provsnap and never an HTTP library. The server is
  the independent witness of the transport, the client, and the downloads,
  so it must not share their code or their HTTP parser.
- `unverifiable-import`, as above.

The core rules also apply through provsnap's own modules. If a core module
imports `provsnap.util` and that module imports `time`, the core's import
statement breaks `core-imports-io`, and the message names the chain. Each
module on a chain is also scanned with `_guards.purity.impurities`, so a
helper that calls `open()` or `datetime.datetime.now()` for the core breaks
`core-disk-access` or `core-banned-api` at the core's import.

The chain follows import statements, and the `__init__.py` of each package
between `provsnap` and an imported module, because Python runs those too.
It does not follow the top-level `provsnap/__init__.py`: every provsnap
import runs it whatever the core chooses, and it will hold the public API,
which imports the engine by design. The chain never enters a third-party
package.

Limits: the guard sees import statements, and calls named `import_module`
or `__import__` whose arguments are literals. It does not see imports made
through `exec` or `eval` (Ruff's `S102` and `S307` flag those), through
`getattr` on a module, `importlib.util`, `sys.modules`, or entry points.
`net-imports-store` and `entry-imports-at-load` take the body of any `if`
whose test is a name or an attribute called `TYPE_CHECKING` for imports
that never run, without checking where that name comes from.
`entry-imports-at-load` takes an import in a class body as one at load,
since a class body runs when its module loads.
"""

import ast
import sys
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from _guards.purity import impurities
from _guards.syntax import (
    CORE,
    PACKAGE,
    ImportStatement,
    SourceFile,
    Violation,
    find_imports,
    load_sources,
    sort_violations,
    within,
)

CORE_FORBIDDEN_LAYERS = tuple(
    f"{PACKAGE}.{name}"
    for name in (
        "_net",
        "_store",
        "_engine",
        "sources",
        "export",
        "cli",
        "testing",
        "aio",
    )
)
"""The provsnap layers that the pure core must not import."""

HTTP_LIBRARIES = (
    "aiohttp",
    "h11",
    "httpcore",
    "httpcore2",
    "httpx",
    "httpx2",
    "niquests",
    "pycurl",
    "requests",
    "urllib3",
)
"""HTTP clients and their protocol layers, which only the transport imports."""

TRANSPORT_MODULE = f"{PACKAGE}._net.transport"
"""The one module that may import an HTTP library."""

_NETWORK = "network access"
_DISK = "disk access"

CORE_FORBIDDEN_LIBRARIES = {
    "anyio": "concurrency and I/O",
    "asyncio": "concurrency and I/O",
    "dbm": _DISK,
    "filecmp": _DISK,
    "fileinput": _DISK,
    "glob": _DISK,
    "http.client": _NETWORK,
    "mmap": _DISK,
    "ntpath": _DISK,
    "os": "the operating system, disk access included",
    "posixpath": _DISK,
    "pyarrow.fs": _DISK,
    "random": "randomness",
    "secrets": "randomness",
    "selectors": "I/O multiplexing",
    "shelve": _DISK,
    "shutil": _DISK,
    "socket": _NETWORK,
    "sqlite3": _DISK,
    "ssl": _NETWORK,
    "subprocess": "child processes",
    "tempfile": _DISK,
    "time": "the clock",
    "urllib.request": _NETWORK,
    **dict.fromkeys(HTTP_LIBRARIES, _NETWORK),
}
"""The modules that the pure core must not import, with what each provides."""

BACKENDS = ("asyncio", "trio")
"""The event-loop backends that no module of the package imports (ADR 0009)."""

CLI_LIBRARY = "typer"
CLI_PACKAGE = f"{PACKAGE}.cli"
"""The package whose modules may import the CLI framework."""

ORACLE_DIR = PurePosixPath("tests/oracle")
"""The independent verifier, relative to the repository."""

TESTS_ROOT = PurePosixPath("tests")
"""The directory on `sys.path` for test helpers, relative to the repository."""

FAULT_DIR = PurePosixPath("tests/fault")
"""The fault server's package, relative to the repository."""

FAULT_SERVER = "fault.server"
"""The fault server's module, whose imports `fault-server-imports` checks."""

SQLITE_LIBRARY = "sqlite3"
CATALOG_MODULE = f"{PACKAGE}._store.catalog"
SANDBOX_MODULE = f"{PACKAGE}._store.sandbox"
SQLITE_MODULES = (CATALOG_MODULE, SANDBOX_MODULE)
"""The modules that may import `sqlite3`: the catalog and the query sandbox."""

FCNTL_LIBRARY = "fcntl"
FCNTL_MODULES = (
    f"{PACKAGE}._net.hostlock",
    f"{PACKAGE}._store.disk",
    f"{PACKAGE}._store.lock",
)
"""The modules that may import `fcntl`: the host lock, the store's seam, and
the store lock."""

NET_PACKAGE = f"{PACKAGE}._net"
STORE_PACKAGE = f"{PACKAGE}._store"
"""The network edge, and the store that it must not import at run time."""

STORECHECK_DIR = PurePosixPath("tests/storecheck")
"""The store checker, relative to the repository."""

STORECHECK_PACKAGE = "storecheck"
"""The store checker's package, as it is imported from `tests/`."""

TABLECHECK_DIR = PurePosixPath("tests/tablecheck")
TABLECHECK_PACKAGE = "tablecheck"
"""The tables' checker, relative to the repository, and its package."""

SOURCES_PACKAGE = f"{PACKAGE}.sources"
TESTING_PACKAGE = f"{PACKAGE}.testing"
AIO_MODULE = f"{PACKAGE}.aio"
PORTS_MODULE = f"{PACKAGE}._ports"
"""The adapters, the test kit for adapters, the async API, and the ports
through which the first two reach the engine's types."""

SOURCES_FORBIDDEN = (
    *(f"{PACKAGE}.{name}" for name in ("_net", "_store", "_engine", "testing", "cli")),
    "httpx2",
    SQLITE_LIBRARY,
)
"""What no module of the adapters imports."""

TESTING_FORBIDDEN = tuple(
    f"{PACKAGE}.{name}" for name in ("_net", "_store", "_engine", "cli")
)
"""What no module of the test kit for adapters imports."""

IO_FORBIDDEN = tuple(
    f"{PACKAGE}.{name}" for name in ("_engine", "sources", "testing", "cli", "aio")
)
"""The layers above the network edge and the store, which neither imports."""

ENTRY_MODULES = (PACKAGE, AIO_MODULE)
ENTRY_FORBIDDEN = (PACKAGE, "pyarrow", CLI_LIBRARY)
"""The public entry points, and what they import only inside a function or
for a type checker."""


def find_layering_violations(root: Path) -> list[Violation]:
    """Check the layering rules over `src/provsnap/`.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies.
    """
    graph = _ImportGraph(load_sources(root))
    violations: list[Violation] = []
    for source in graph.sources.values():
        for statement in graph.imports[source.module]:
            violations.extend(_check_statement(source, statement, graph))
    return sort_violations(violations)


def find_oracle_violations(root: Path) -> list[Violation]:
    """Check that no independent witness in `tests/` imports provsnap.

    The witnesses are the verifier of locks in `tests/oracle/`, the checker of
    a store directory in `tests/storecheck/`, and the checker of its tables in
    `tests/tablecheck/`.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies.
    """
    violations: list[Violation] = []
    for source in load_sources(root, ORACLE_DIR, TESTS_ROOT):
        for statement in find_imports(source):
            if statement.unresolved is not None:
                violations.append(_unverifiable(source, statement))
            if any(within(module, PACKAGE) for module in statement.modules):
                violations.append(
                    source.violation(
                        statement.node,
                        "oracle-imports-provsnap",
                        "imports provsnap; the independent verifier must reach its"
                        " results without provsnap's code",
                    )
                )
    modules = _TestModules(root)
    violations.extend(
        _witness_violations(
            root,
            modules,
            _Witness(
                STORECHECK_DIR,
                STORECHECK_PACKAGE,
                "storecheck-imports-provsnap",
                "the store checker is the independent witness of the store",
            ),
        )
    )
    violations.extend(
        _witness_violations(
            root,
            modules,
            _Witness(
                TABLECHECK_DIR,
                TABLECHECK_PACKAGE,
                "tablecheck-imports-provsnap",
                "the tables' checker is the independent witness of the record-set"
                " tables",
            ),
        )
    )
    return sort_violations(violations)


@dataclass(frozen=True, slots=True)
class _Witness:
    """A checker in `tests/` that must reach its answers without provsnap.

    Attributes:
        directory: Its package's directory, relative to the repository.
        package: Its package, as it is imported from `tests/`.
        rule: The rule that it breaks by reaching provsnap.
        role: What it witnesses, for the message.
    """

    directory: PurePosixPath
    package: str
    rule: str
    role: str


def _witness_violations(
    root: Path, modules: "_TestModules", witness: _Witness
) -> list[Violation]:
    # Each import of a witness, followed through the other modules of
    # `tests/` that it runs, such as the blind verifier, so that a helper
    # cannot bring provsnap in.
    violations: list[Violation] = []
    for source in load_sources(root, witness.directory, TESTS_ROOT):
        for statement in find_imports(source):
            if statement.unresolved is not None:
                violations.append(_unverifiable(source, statement))
                continue
            chain = modules.provsnap_chain(statement, witness.package)
            if chain is None:
                continue
            *through, reached = chain
            via = f" through {' -> '.join(through)}" if through else ""
            violations.append(
                source.violation(
                    statement.node,
                    witness.rule,
                    f"imports {reached}{via}; {witness.role}, so it must reach its"
                    " answers without provsnap's code",
                )
            )
    return violations


class _TestModules:
    """The modules below `tests/`, each parsed when an import first reaches it."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._parsed: dict[str, SourceFile | None] = {}

    def provsnap_chain(
        self, statement: ImportStatement, own: str
    ) -> tuple[str, ...] | None:
        """Find how a statement reaches provsnap, if it does.

        Args:
            statement: An import of a module of a witness.
            own: The witness's package, whose modules are checked one by one
                and so are not followed.

        Returns:
            The modules of `tests/` on the way, then the provsnap module
            reached; `None` when the statement reaches none.
        """
        queue: deque[tuple[ImportStatement, tuple[str, ...]]] = deque([(statement, ())])
        seen: set[str] = set()
        while queue:
            current, chain = queue.popleft()
            for module in current.modules:
                if within(module, PACKAGE):
                    return (*chain, module)
            for module in _with_prefixes(current.modules):
                if module in seen or within(module, own):
                    continue
                seen.add(module)
                source = self._source(module)
                if source is not None:
                    queue.extend(
                        (inner, (*chain, module)) for inner in find_imports(source)
                    )
        return None

    def _source(self, module: str) -> SourceFile | None:
        if module not in self._parsed:
            self._parsed[module] = self._load(module)
        return self._parsed[module]

    def _load(self, module: str) -> SourceFile | None:
        base = self._root.joinpath(*TESTS_ROOT.parts, *module.split("."))
        candidates = (
            (base.with_name(f"{base.name}.py"), False),
            (base / "__init__.py", True),
        )
        for path, is_package in candidates:
            if path.is_file():
                relative = PurePosixPath(path.relative_to(self._root).as_posix())
                tree = ast.parse(path.read_bytes(), filename=str(relative))
                return SourceFile(relative, module, is_package, tree)
        return None


def _with_prefixes(modules: tuple[str, ...]) -> list[str]:
    # Each module and each package above it, since Python runs those first.
    found: list[str] = []
    for module in modules:
        parts = module.split(".")
        found.extend(".".join(parts[:end]) for end in range(1, len(parts) + 1))
    return list(dict.fromkeys(found))


def find_fault_server_violations(root: Path) -> list[Violation]:
    """Check that the fault server imports the standard library alone.

    The check starts at `tests/fault/server.py` and follows each import of
    another module of `tests/fault/`, and of the packages between it and
    `tests/`, so a helper that the server imports obeys the same rule.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies
        or has no fault server.
    """
    sources = {
        source.module: source for source in load_sources(root, FAULT_DIR, TESTS_ROOT)
    }
    if FAULT_SERVER not in sources:
        return []
    violations: list[Violation] = []
    queue = deque([FAULT_SERVER])
    seen = {FAULT_SERVER}
    while queue:
        source = sources[queue.popleft()]
        for statement in find_imports(source):
            if statement.unresolved is not None:
                violations.append(_unverifiable(source, statement))
            for module in _witness_imports(statement, sources):
                followed = [
                    name for name in (module, *_ancestors(module)) if name in sources
                ]
                if followed:
                    for name in followed:
                        if name not in seen:
                            seen.add(name)
                            queue.append(name)
                    continue
                problem = _witness_problem(module)
                if problem is not None:
                    violations.append(
                        source.violation(
                            statement.node, "fault-server-imports", problem
                        )
                    )
    return sort_violations(violations)


def _witness_imports(
    statement: ImportStatement, sources: dict[str, SourceFile]
) -> list[str]:
    # For `from a import b`, `a` is imported, and `a.b` too when it is a
    # module of the server's package; otherwise `b` is a name in `a`.
    if statement.from_module is None:
        return list(statement.modules)
    names = [name for name in statement.modules[1:] if name in sources]
    return [statement.from_module, *names]


def _witness_problem(module: str) -> str | None:
    if within(module, PACKAGE):
        return (
            f"imports {module}; the fault server is the independent witness of"
            " provsnap's network code, so it must reach its answers without it"
        )
    for library in HTTP_LIBRARIES:
        if within(module, library):
            return (
                f"imports {library}, an HTTP library; the fault server speaks HTTP"
                " with the standard library alone, so it shares no parser with"
                " the transport it checks"
            )
    if module.partition(".")[0] not in sys.stdlib_module_names:
        return (
            f"imports {module}, which is outside the standard library; the fault"
            " server uses the standard library and its own package alone"
        )
    return None


@dataclass(frozen=True, slots=True, order=True)
class _Breach:
    """Something forbidden that a chain of package modules reaches.

    Attributes:
        rule: The short name of the broken rule.
        detail: A forbidden module or layer, or a finding with its line.
    """

    rule: str
    detail: str


class _ImportGraph:
    """The import statements of every module in the package, and their edges."""

    def __init__(self, sources: list[SourceFile]) -> None:
        """Index the package's modules and their imports.

        Args:
            sources: Every parsed module of the package.
        """
        self.sources = {source.module: source for source in sources}
        self.imports = {source.module: list(find_imports(source)) for source in sources}
        self._guarded: dict[str, set[int]] = {}
        self._deferred: dict[str, set[int]] = {}

    def runs(self, module: str, statement: ImportStatement) -> bool:
        """Say whether an import runs, as one outside `if TYPE_CHECKING:` does.

        Args:
            module: The module that holds the statement.
            statement: One of its imports.

        Returns:
            `False` when the statement lies in the body of an `if` whose test
            is `TYPE_CHECKING` or `typing.TYPE_CHECKING`; `True` otherwise.
        """
        if module not in self._guarded:
            self._guarded[module] = _type_checking_nodes(self.sources[module].tree)
        return id(statement.node) not in self._guarded[module]

    def at_load(self, module: str, statement: ImportStatement) -> bool:
        """Say whether an import runs when its module loads.

        Args:
            module: The module that holds the statement.
            statement: One of its imports.

        Returns:
            `True` when the statement runs and lies in no function's body.
        """
        if module not in self._deferred:
            self._deferred[module] = _function_nodes(self.sources[module].tree)
        deferred = id(statement.node) in self._deferred[module]
        return self.runs(module, statement) and not deferred

    def store_chain(self, statement: ImportStatement) -> tuple[str, ...] | None:
        """Find how a statement of the network edge reaches the store at run time.

        The search follows run-time imports through provsnap's modules outside
        the network edge, which is checked module by module, the core, which
        may not import the store, and the top-level package.

        Args:
            statement: A run-time import of a module of `provsnap._net`.

        Returns:
            The modules on the way, then the store's module reached; `None`
            when the statement reaches none.
        """
        queue: deque[tuple[str, tuple[str, ...]]] = deque()
        seen: set[str] = set()
        for edge in self.edges(statement):
            if _searched_for_the_store(edge):
                seen.add(edge)
                queue.append((edge, (edge,)))
        while queue:
            module, chain = queue.popleft()
            for inner in self.imports[module]:
                if not self.runs(module, inner):
                    continue
                for target in inner.modules:
                    if within(target, STORE_PACKAGE):
                        return (*chain, target)
                for edge in self.edges(inner):
                    if edge not in seen and _searched_for_the_store(edge):
                        seen.add(edge)
                        queue.append((edge, (*chain, edge)))
        return None

    def edges(self, statement: ImportStatement) -> list[str]:
        """The package modules that a statement makes Python run.

        `from a import b` imports the module `a.b` if that file exists;
        otherwise `b` is an attribute, and the statement imports `a`. Each
        package between the top-level package and an imported module counts
        too, because Python runs its `__init__.py` first.
        """
        if statement.from_module is None:
            edges = [name for name in statement.modules if name in self.imports]
        else:
            names = statement.modules[1:]
            edges = [name for name in names if name in self.imports]
            if (not names or len(edges) < len(names)) and (
                statement.from_module in self.imports
            ):
                edges.append(statement.from_module)
        ancestors = [
            parent
            for edge in edges
            for parent in _ancestors(edge)
            if parent in self.imports
        ]
        return list(dict.fromkeys([*edges, *ancestors]))

    def breaches_from(self, start: str) -> dict[_Breach, tuple[str, ...]]:
        """Find what is forbidden to the core and reachable from a module.

        Args:
            start: A package module outside the core.

        Returns:
            Each forbidden import or impure use, with the shortest chain of
            package modules that reaches it, starting at `start`.
        """
        found: dict[_Breach, tuple[str, ...]] = {}
        queue: deque[tuple[str, tuple[str, ...]]] = deque([(start, (start,))])
        seen = {start}
        while queue:
            module, chain = queue.popleft()
            for finding in impurities(self.sources[module]):
                breach = _Breach(
                    finding.rule,
                    f"{module}, whose line {finding.node.lineno} {finding.message}",
                )
                found.setdefault(breach, chain)
            for statement in self.imports[module]:
                for target in _core_forbidden(statement):
                    found.setdefault(_Breach(_module_rule(target), target), chain)
                for edge in self.edges(statement):
                    if edge not in seen and _followed(edge):
                        seen.add(edge)
                        queue.append((edge, (*chain, edge)))
        return found


def _ancestors(module: str) -> list[str]:
    # The packages strictly between the top-level package and the module.
    parts = module.split(".")
    return [".".join(parts[:end]) for end in range(2, len(parts))]


def _followed(module: str) -> bool:
    # Core modules are checked on their own, and a forbidden layer is already
    # reported where it is imported, so neither is searched again.
    return not within(module, CORE) and not any(
        within(module, layer) for layer in CORE_FORBIDDEN_LAYERS
    )


def _core_forbidden(statement: ImportStatement) -> list[str]:
    forbidden = [*CORE_FORBIDDEN_LAYERS, *CORE_FORBIDDEN_LIBRARIES]
    return [
        target
        for target in forbidden
        if any(within(module, target) for module in statement.modules)
    ]


def _module_rule(target: str) -> str:
    if target in CORE_FORBIDDEN_LIBRARIES:
        return "core-imports-io"
    return "core-imports-layer"


def _check_statement(
    source: SourceFile, statement: ImportStatement, graph: _ImportGraph
) -> Iterator[Violation]:
    if statement.unresolved is not None:
        yield _unverifiable(source, statement)
    yield from _boundary_violations(source, statement)
    if within(source.module, CORE):
        yield from _core_violations(source, statement, graph)
    if within(source.module, NET_PACKAGE) and graph.runs(source.module, statement):
        yield from _net_violations(source, statement, graph)
    yield from _direct_layer_violations(source, statement)
    if source.module in ENTRY_MODULES and graph.at_load(source.module, statement):
        for target in _targets(statement, ENTRY_FORBIDDEN):
            reached = next(m for m in statement.modules if within(m, target))
            yield source.violation(
                statement.node,
                "entry-imports-at-load",
                f"imports {reached} when {source.module} loads; it imports provsnap,"
                " pyarrow, and typer only inside a function or under"
                " `if TYPE_CHECKING:`, so that importing it loads no engine",
            )


def _direct_layer_violations(
    source: SourceFile, statement: ImportStatement
) -> Iterator[Violation]:
    # The rules that count a module's own imports only, so that a module may
    # import `provsnap._ports`, which imports the engine's types from where
    # they live.
    if within(source.module, SOURCES_PACKAGE):
        for target in _targets(statement, SOURCES_FORBIDDEN):
            yield source.violation(
                statement.node,
                "sources-imports-layer",
                f"imports {target}; an adapter reaches the engine's types through"
                f" {PORTS_MODULE} alone",
            )
    if within(source.module, TESTING_PACKAGE):
        for target in _targets(statement, TESTING_FORBIDDEN):
            yield source.violation(
                statement.node,
                "testing-imports-layer",
                f"imports {target}; the test kit for adapters reaches the engine's"
                f" types through {PORTS_MODULE} alone",
            )
    if within(source.module, NET_PACKAGE) or within(source.module, STORE_PACKAGE):
        for target in _targets(statement, IO_FORBIDDEN):
            yield source.violation(
                statement.node,
                "io-imports-upper-layer",
                f"imports {target}; the network edge and the store lie below the"
                " engine, the adapters, the test kit, the CLI, and the async API,"
                " and import nothing of them",
            )


def _targets(statement: ImportStatement, forbidden: tuple[str, ...]) -> list[str]:
    # Each forbidden module or package that the statement imports, once.
    return [
        target
        for target in forbidden
        if any(within(module, target) for module in statement.modules)
    ]


def _net_violations(
    source: SourceFile, statement: ImportStatement, graph: _ImportGraph
) -> Iterator[Violation]:
    reached = next(
        (module for module in statement.modules if within(module, STORE_PACKAGE)),
        None,
    )
    through = ""
    if reached is None:
        chain = graph.store_chain(statement)
        if chain is None:
            return
        *on_the_way, reached = chain
        through = f" through {' -> '.join(on_the_way)}"
    yield source.violation(
        statement.node,
        "net-imports-store",
        f"imports {reached}{through} at run time; the network edge imports"
        " nothing of the store, which imports the network's types instead"
        " (ADR 0066)",
    )


def _searched_for_the_store(module: str) -> bool:
    # The modules that the search of `net-imports-store` enters. It skips the
    # network edge, whose modules are checked one by one, and the store, which
    # is what it looks for. It also skips the core, which may not import the
    # store, and the top-level package, which every import runs.
    return module != PACKAGE and not any(
        within(module, layer) for layer in (NET_PACKAGE, STORE_PACKAGE, CORE)
    )


def _type_checking_nodes(tree: ast.Module) -> set[int]:
    # The identity of every node in the body of an `if TYPE_CHECKING:` or an
    # `if typing.TYPE_CHECKING:`, whose imports a type checker reads and
    # Python never runs. Its `else` branch runs.
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            for statement in node.body:
                guarded.update(id(inner) for inner in ast.walk(statement))
    return guarded


def _function_nodes(tree: ast.Module) -> set[int]:
    # The identity of every node in a function's body, a lambda's included,
    # which runs when the function is called and not when its module loads.
    # A default value and a decorator run at load, so they are left out.
    deferred: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for statement in node.body:
                deferred.update(id(inner) for inner in ast.walk(statement))
        elif isinstance(node, ast.Lambda):
            deferred.update(id(inner) for inner in ast.walk(node.body))
    return deferred


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _boundary_violations(
    source: SourceFile, statement: ImportStatement
) -> Iterator[Violation]:
    modules = statement.modules
    if source.module != TRANSPORT_MODULE:
        for library in HTTP_LIBRARIES:
            if any(within(module, library) for module in modules):
                yield source.violation(
                    statement.node,
                    "http-library-outside-transport",
                    f"imports {library}; only {TRANSPORT_MODULE} may import an"
                    " HTTP library",
                )
    if not within(source.module, CLI_PACKAGE) and any(
        within(module, CLI_LIBRARY) for module in modules
    ):
        yield source.violation(
            statement.node,
            "typer-outside-cli",
            f"imports {CLI_LIBRARY}; only {CLI_PACKAGE} may import the CLI framework",
        )
    for backend in BACKENDS:
        if any(within(module, backend) for module in modules):
            yield source.violation(
                statement.node,
                "backend-import",
                f"imports {backend}; the same code runs on asyncio and trio through"
                " anyio, so no module of the package imports either backend",
            )
    # The core's own rule already refuses `sqlite3` there, as disk access.
    if (
        source.module not in SQLITE_MODULES
        and not within(source.module, CORE)
        and any(within(module, SQLITE_LIBRARY) for module in modules)
    ):
        yield source.violation(
            statement.node,
            "sqlite-outside-catalog",
            f"imports {SQLITE_LIBRARY}; only {', '.join(SQLITE_MODULES)} may import"
            " it, so that no SQLite type crosses a port",
        )
    if source.module not in FCNTL_MODULES and any(
        within(module, FCNTL_LIBRARY) for module in modules
    ):
        yield source.violation(
            statement.node,
            "fcntl-outside-locks",
            f"imports {FCNTL_LIBRARY}; only {', '.join(FCNTL_MODULES)} may import it",
        )


def _core_violations(
    source: SourceFile, statement: ImportStatement, graph: _ImportGraph
) -> Iterator[Violation]:
    for target in _core_forbidden(statement):
        breach = _Breach(_module_rule(target), target)
        yield _core_violation(source, statement, breach, ())
    breaches: dict[_Breach, tuple[str, ...]] = {}
    for edge in graph.edges(statement):
        if _followed(edge):
            for breach, chain in graph.breaches_from(edge).items():
                breaches.setdefault(breach, chain)
    for breach, chain in sorted(breaches.items()):
        yield _core_violation(source, statement, breach, chain)


def _core_violation(
    source: SourceFile,
    statement: ImportStatement,
    breach: _Breach,
    chain: tuple[str, ...],
) -> Violation:
    through = f" through {' -> '.join(chain)}" if chain else ""
    if breach.rule == "core-imports-io":
        provides = CORE_FORBIDDEN_LIBRARIES[breach.detail]
        message = (
            f"imports {breach.detail}{through}; the pure core must not use {provides}"
        )
    elif breach.rule == "core-imports-layer":
        message = (
            f"imports {breach.detail}{through}; the pure core must not depend on an"
            " I/O layer"
        )
    else:
        # An impurity's detail starts with the module it is in, which is the
        # last module of the chain.
        message = f"reaches {' -> '.join((*chain[:-1], breach.detail))}"
    return source.violation(statement.node, breach.rule, message)


def _unverifiable(source: SourceFile, statement: ImportStatement) -> Violation:
    return source.violation(
        statement.node,
        "unverifiable-import",
        f"{statement.unresolved}, so the layering rules cannot check what it"
        " imports; import the module by name",
    )
