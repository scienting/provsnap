# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The Parquet read guard: every Parquet read uses the one read mode.

Some of pyarrow's Parquet reads may fault at the interpreter's exit when
Arrow's threads or its buffers filled ahead are still alive. So the
product, its tests, and the tables' witness read Parquet in one mode alone:
a file is opened as
`pq.ParquetFile(source, pre_buffer=False, page_checksum_verification=True)`,
its metadata and schema are that object's `metadata` and `schema_arrow`, and
its rows are read through `iter_batches(..., use_threads=False)` and nothing
else. Its page checksums are verified on every read, as the record-set table
format promises. The guard reads every Python file under `src/` and `tests/`
and has three rules:

- `parquet-forbidden-api`: no use of `read_table`, `read_pandas`,
  `ParquetDataset`, `ParquetReader`, `read_metadata`, or `read_schema` of
  `pyarrow.parquet`, which read with Arrow's defaults or around
  `ParquetFile`. No import of `pyarrow.dataset`, and no import or use of
  `pyarrow._parquet`, the compiled module below `pyarrow.parquet`. No call
  of a method named `scan_contents`, `read_pandas`, `read_row_group`, or
  `read_row_groups`, whatever its arguments. Neither a call of `read` nor a
  use of the `reader` attribute on a `ParquetFile`, whose reader reads with
  Arrow's threads. A receiver is a `ParquetFile` when it is a call of
  `ParquetFile` itself, or a name or an attribute that the file binds to
  one, by an assignment, a `with`, or an annotation. A name that a class
  body binds or annotates so, as a field of a data class, binds
  `self.<name>` as well.
- `parquet-read-mode`: every call of `ParquetFile` passes
  `pre_buffer=False` and `page_checksum_verification=True`, and every call
  of a method named `iter_batches` passes `use_threads=False`. A literal
  `False` or `True` is required; a call that unpacks `*args` or `**kwargs`
  fails, because it hides its arguments.
- `parquet-file-outside-tables`: in `src/`, only `_store/tables.py` calls
  `ParquetFile`, so that every read in the product opens its file through
  the store's descriptor walk.

Names are resolved through each file's imports, so `pq.read_table`, an
alias of `pyarrow.parquet`, and `from pyarrow.parquet import read_table` are
one name; a name of `pyarrow.parquet` or of any module below it counts. A
method is matched by its name alone, as syntax cannot tell its receiver's
type, except `read` and the attribute `reader`, whose names are too common.
Beyond the guard is a `ParquetFile` that reaches `read` or `reader`
through a container, a function's result, or an attribute of an object
other than `self`, such as `holder.parquet` for a field that a class
declares. So is a method of the class called unbound or through `getattr`.
Ruff's banned-API list is not used, because it cannot require an argument.
"""

import ast
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

from _guards.syntax import (
    SOURCE_ROOT,
    SourceFile,
    Violation,
    argument,
    find_imports,
    has_unpacking,
    import_aliases,
    load_sources,
    qualified_names,
    sort_violations,
    within,
)

PARQUET = "pyarrow.parquet"
DATASET = "pyarrow.dataset"
COMPILED = "pyarrow._parquet"
TESTS_ROOT = PurePosixPath("tests")
TABLES_MODULE = PurePosixPath("src/provsnap/_store/tables.py")
"""The one module of the product that may call `ParquetFile`."""

FILE = "ParquetFile"
FORBIDDEN_NAMES = frozenset(
    {
        "read_table",
        "read_pandas",
        "ParquetDataset",
        "ParquetReader",
        "read_metadata",
        "read_schema",
    }
)
"""The names of `pyarrow.parquet` that read outside the one read mode."""

FORBIDDEN_METHODS = frozenset(
    {"scan_contents", "read_pandas", "read_row_group", "read_row_groups"}
)
"""Methods that read a file's rows other than in batches."""

READ = "read"
READER = "reader"
"""The method of `ParquetFile` that reads a whole file, and its attribute
that holds the compiled reader, refused on one."""

FILE_KEYWORDS = (("pre_buffer", False), ("page_checksum_verification", True))
"""The keyword arguments that every `ParquetFile` call passes, with their values."""

BATCHES = "iter_batches"
BATCHES_THREADS = 3
"""The one method that reads rows, and the 0-based position of its
`use_threads` among its arguments, `self` left out."""

FORBIDDEN_API = "parquet-forbidden-api"
READ_MODE = "parquet-read-mode"
FILE_OUTSIDE_TABLES = "parquet-file-outside-tables"

_ONE_MODE = (
    f"use {FILE}(source, pre_buffer=False, page_checksum_verification=True), its"
    " metadata and schema_arrow, and iter_batches(..., use_threads=False)"
)


def find_parquet_violations(root: Path) -> list[Violation]:
    """Check every Parquet read under `src/` and `tests/` of a tree.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file, line, and rule.
    """
    violations: list[Violation] = []
    sources = [
        *load_sources(root, SOURCE_ROOT, SOURCE_ROOT),
        *load_sources(root, TESTS_ROOT, TESTS_ROOT),
    ]
    for source in sources:
        violations.extend(_check(source))
    return sort_violations(violations)


def _check(source: SourceFile) -> Iterator[Violation]:
    aliases = import_aliases(source)
    for statement in find_imports(source):
        for module in (DATASET, COMPILED):
            if any(within(name, module) for name in statement.modules):
                yield source.violation(
                    statement.node, FORBIDDEN_API, f"imports {module}; {_ONE_MODE}"
                )
    files = _file_names(source, aliases)
    in_product = source.path.parts[0] == SOURCE_ROOT.name
    outside = in_product and source.path != TABLES_MODULE
    for node in ast.walk(source.tree):
        if isinstance(node, ast.Name | ast.Attribute):
            yield from _check_name(source, node, aliases, files)
        elif isinstance(node, ast.Call):
            yield from _check_call(source, node, aliases, files, outside=outside)


def _check_name(
    source: SourceFile,
    node: ast.Name | ast.Attribute,
    aliases: Mapping[str, frozenset[str]],
    files: frozenset[str],
) -> Iterator[Violation]:
    forbidden = _parquet_names(node, aliases) & FORBIDDEN_NAMES
    if forbidden:
        yield source.violation(
            node,
            FORBIDDEN_API,
            f"uses {PARQUET}.{min(forbidden)}, which reads outside the one"
            f" read mode; {_ONE_MODE}",
        )
    if COMPILED in qualified_names(node, aliases):
        yield source.violation(
            node,
            FORBIDDEN_API,
            f"uses {COMPILED}, which reads outside the one read mode; {_ONE_MODE}",
        )
    if (
        isinstance(node, ast.Attribute)
        and node.attr == READER
        and _is_file(node.value, aliases, files)
    ):
        yield source.violation(
            node,
            FORBIDDEN_API,
            f"uses the {READER} of a {FILE}, which reads rows outside the one"
            f" read mode; {_ONE_MODE}",
        )


def _parquet_names(node: ast.expr, aliases: Mapping[str, frozenset[str]]) -> set[str]:
    # The last part of each name of `pyarrow.parquet`, or of a module below
    # it, that a name or a dotted name may refer to. An attribute's own value
    # is a shorter dotted name, which the walk visits on its own.
    found: set[str] = set()
    for name in qualified_names(node, aliases):
        module, _, last = name.rpartition(".")
        if within(module, PARQUET):
            found.add(last)
    return found


def _check_call(
    source: SourceFile,
    call: ast.Call,
    aliases: Mapping[str, frozenset[str]],
    files: frozenset[str],
    *,
    outside: bool,
) -> Iterator[Violation]:
    if FILE in _parquet_names(call.func, aliases):
        if outside:
            yield source.violation(
                call,
                FILE_OUTSIDE_TABLES,
                f"calls {FILE} outside {TABLES_MODULE}, the one module of the"
                " product that reads Parquet",
            )
        missing = [
            f"{keyword}={value}"
            for keyword, value in FILE_KEYWORDS
            if has_unpacking(call) or not _is(_keyword(call, keyword), value=value)
        ]
        if missing:
            yield source.violation(
                call,
                READ_MODE,
                f"calls {FILE} without {' and '.join(missing)}; {_ONE_MODE}",
            )
    if not isinstance(call.func, ast.Attribute):
        return
    method = call.func.attr
    # A function of `pyarrow.parquet` with a method's name, as
    # `pq.read_pandas`, is reported as a name already.
    named = bool(_parquet_names(call.func, aliases) & FORBIDDEN_NAMES)
    if (method in FORBIDDEN_METHODS and not named) or (
        method == READ and _is_file(call.func.value, aliases, files)
    ):
        yield source.violation(
            call,
            FORBIDDEN_API,
            f"calls {method}, which reads rows outside the one read mode; {_ONE_MODE}",
        )
    elif method == BATCHES and (
        has_unpacking(call)
        or not _is(argument(call, BATCHES_THREADS, "use_threads"), value=False)
    ):
        yield source.violation(
            call,
            READ_MODE,
            f"calls {BATCHES} without use_threads=False; {_ONE_MODE}",
        )


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    # `ParquetFile` takes these arguments by keyword only.
    return next((item.value for item in call.keywords if item.arg == name), None)


def _is(node: ast.expr | None, *, value: bool) -> bool:
    return isinstance(node, ast.Constant) and node.value is value


def _is_file(
    receiver: ast.expr, aliases: Mapping[str, frozenset[str]], files: frozenset[str]
) -> bool:
    # A receiver is a `ParquetFile` when it is a call of one, or a name or
    # an attribute chain that the file binds to one.
    if isinstance(receiver, ast.Call):
        return FILE in _parquet_names(receiver.func, aliases)
    text = _dotted(receiver)
    return text is not None and text in files


def _file_names(
    source: SourceFile, aliases: Mapping[str, frozenset[str]]
) -> frozenset[str]:
    # The names and attribute chains, such as `parquet` or `self._file`,
    # that the file binds to a `ParquetFile` anywhere, whatever their scope:
    # by an assignment of a call of one, by a `with` of one, or by an
    # annotation that names the class. A name that a class body binds so is
    # also the attribute of `self` that the class's methods read.
    names = {
        text
        for node in ast.walk(source.tree)
        for text in _bound(node, aliases)
        if text is not None
    }
    names.update(
        f"self.{text}"
        for node in ast.walk(source.tree)
        if isinstance(node, ast.ClassDef)
        for statement in node.body
        for text in _bound(statement, aliases)
        if text is not None and "." not in text
    )
    return frozenset(names)


def _bound(
    node: ast.AST, aliases: Mapping[str, frozenset[str]]
) -> Iterator[str | None]:
    # What one node binds to a `ParquetFile`, if anything.
    if isinstance(node, ast.Assign) and _is_file_call(node.value, aliases):
        yield from (_dotted(target) for target in node.targets)
    elif (isinstance(node, ast.NamedExpr) and _is_file_call(node.value, aliases)) or (
        isinstance(node, ast.AnnAssign)
        and (
            _is_file_call(node.value, aliases) or _names_file(node.annotation, aliases)
        )
    ):
        yield _dotted(node.target)
    elif (
        isinstance(node, ast.withitem)
        and node.optional_vars is not None
        and _is_file_call(node.context_expr, aliases)
    ):
        yield _dotted(node.optional_vars)
    elif isinstance(node, ast.arg) and _names_file(node.annotation, aliases):
        yield node.arg


def _is_file_call(
    value: ast.expr | None, aliases: Mapping[str, frozenset[str]]
) -> bool:
    return isinstance(value, ast.Call) and FILE in _parquet_names(value.func, aliases)


def _names_file(
    annotation: ast.expr | None, aliases: Mapping[str, frozenset[str]]
) -> bool:
    # An annotation names the class directly, in a union, or in quotes.
    if annotation is None:
        return False
    return any(
        (
            isinstance(node, ast.Name | ast.Attribute)
            and FILE in _parquet_names(node, aliases)
        )
        or (isinstance(node, ast.Constant) and FILE in str(node.value))
        for node in ast.walk(annotation)
    )


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])
