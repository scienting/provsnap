# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The purity guard: what the pure core's code may call.

Rule `core-disk-access`, checked over the pure core, `src/provsnap/_core/`:

- No call to the `open` builtin, or to a function that opens a file by its
  path: `io.open`, `io.open_code`, `codecs.open`, `gzip.open`,
  `bz2.open`, `lzma.open`, `tarfile.open`, `pyarrow.OSFile`,
  `pyarrow.memory_map`, or `pyarrow.create_memory_map`;
- No use of `pathlib.Path`, `pathlib.PosixPath`, or
  `pathlib.WindowsPath`. The pure `PurePath` family stays allowed;
- Nothing from `io` except `BytesIO`, `StringIO`, and the abstract types
  `IOBase`, `RawIOBase`, `BufferedIOBase`, and `TextIOBase`, and no use
  of the `io` module itself as a value.

The layering guard bans whole modules that touch the disk, such as `os`,
`shutil`, `tempfile`, `glob`, and `sqlite3`, and follows those bans
through provsnap's own modules.

Along import chains, the layering guard also runs `impurities` over each
provsnap module that a core module reaches, so a helper outside the core
cannot do for the core what the core may not do itself. Besides this module's
disk rule, that scan applies the dotted entries of Ruff's banned-API list for
the core, read from `ruff.toml`, such as `datetime.datetime.now`.
Ruff applies that list only to files inside the core; its module entries,
such as `time`, are in the layering guard's module list.

Limits: names are matched syntactically, through the file's imports. `open`
is flagged even where a local function shadows it. Functions that accept
either a path or an in-memory buffer, such as `pyarrow.parquet.read_table`,
`pyarrow.ipc.open_file`, `pyarrow.csv.read_csv`, and `zipfile.ZipFile`,
are not flagged, because the guard cannot see which one they receive.
"""

import ast
import functools
import tomllib
from dataclasses import dataclass
from pathlib import Path

from _guards.syntax import (
    CORE,
    REPOSITORY,
    SourceFile,
    Violation,
    find_imports,
    import_aliases,
    load_sources,
    qualified_names,
    sort_violations,
    within,
)

RULE = "core-disk-access"
BANNED_API_RULE = "core-banned-api"

FILE_OPENERS = frozenset(
    {
        "bz2.open",
        "codecs.open",
        "gzip.open",
        "io.open",
        "io.open_code",
        "lzma.open",
        "pyarrow.OSFile",
        "pyarrow.create_memory_map",
        "pyarrow.memory_map",
        "tarfile.open",
    }
)
"""Functions and classes that open a file by its path."""

PATH_CLASSES = frozenset({"pathlib.Path", "pathlib.PosixPath", "pathlib.WindowsPath"})
"""The concrete path classes, which reach the filesystem."""

IO_ALLOWED = frozenset(
    {
        "BufferedIOBase",
        "BytesIO",
        "IOBase",
        "RawIOBase",
        "StringIO",
        "TextIOBase",
    }
)
"""The names in `io` that hold data in memory or only name a type."""

_BANNED_API_TABLE = ("lint", "flake8-tidy-imports", "banned-api")


@dataclass(frozen=True, slots=True)
class Finding:
    """One impure use in one file, before it is tied to a rule's report.

    Attributes:
        node: The offending statement or expression.
        rule: The short name of the broken rule.
        message: What the code does, phrased to follow "line N".
    """

    node: ast.stmt | ast.expr
    rule: str
    message: str


def find_disk_access_violations(root: Path) -> list[Violation]:
    """Check the disk-access rule over `src/provsnap/_core/`.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies.
    """
    violations = [
        source.violation(finding.node, finding.rule, finding.message)
        for source in load_sources(root)
        if within(source.module, CORE)
        for finding in disk_access(source)
    ]
    return sort_violations(violations)


def impurities(source: SourceFile) -> list[Finding]:
    """Find what a module does that the pure core may not do.

    Args:
        source: A parsed module, usually one that the core imports.

    Returns:
        Its disk accesses and its uses of banned APIs.
    """
    return [*disk_access(source), *banned_api_uses(source, banned_apis())]


@functools.cache
def banned_apis(ruff_toml: Path = REPOSITORY / "ruff.toml") -> dict[str, str]:
    """Read the dotted entries of Ruff's banned-API list for the core.

    Args:
        ruff_toml: Ruff's configuration file, which holds the list.

    Returns:
        Each banned dotted name, such as `uuid.uuid4`, mapped to Ruff's
        message for it.
    """
    table: object = tomllib.loads(ruff_toml.read_text(encoding="utf-8"))
    for key in _BANNED_API_TABLE:
        table = table.get(key, {}) if isinstance(table, dict) else {}
    if not isinstance(table, dict):
        return {}
    return {
        str(name): str(entry.get("msg", "")) if isinstance(entry, dict) else ""
        for name, entry in table.items()
        if "." in str(name)
    }


def banned_api_uses(source: SourceFile, banned: dict[str, str]) -> list[Finding]:
    """Find imports and uses of banned dotted APIs in a module.

    Args:
        source: The parsed module.
        banned: Banned dotted names mapped to the reason for each.

    Returns:
        One finding per import statement or outermost attribute that names a
        banned API.
    """
    findings: list[Finding] = []
    for statement in find_imports(source):
        for name, reason in banned.items():
            if any(within(module, name) for module in statement.modules):
                findings.append(
                    Finding(
                        statement.node, BANNED_API_RULE, f"imports {name}: {reason}"
                    )
                )
    for node, names in _outermost_attributes(source):
        for name, reason in banned.items():
            if any(within(candidate, name) for candidate in names):
                findings.append(
                    Finding(node, BANNED_API_RULE, f"uses {name}: {reason}")
                )
    return findings


def disk_access(source: SourceFile) -> list[Finding]:
    """Find a module's uses of the disk under the `core-disk-access` rule.

    Args:
        source: The parsed module.

    Returns:
        One finding per offending import, call, or attribute.
    """
    findings: list[Finding] = []
    for statement in find_imports(source):
        for module in statement.modules:
            reason = _disk_reason(module)
            if reason is not None:
                findings.append(Finding(statement.node, RULE, f"imports {reason}"))
    for node, names in _outermost_attributes(source):
        reasons = sorted({r for name in names if (r := _disk_reason(name)) is not None})
        findings.extend(Finding(node, RULE, f"uses {reason}") for reason in reasons)
    aliases = import_aliases(source)
    attribute_bases = {
        id(node.value)
        for node in ast.walk(source.tree)
        if isinstance(node, ast.Attribute)
    }
    for node in ast.walk(source.tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "open"
        ):
            findings.append(
                Finding(node, RULE, "calls open(), which reads or writes a file")
            )
        elif (
            isinstance(node, ast.Name)
            and id(node) not in attribute_bases
            and "io" in aliases.get(node.id, frozenset())
        ):
            findings.append(
                Finding(
                    node,
                    RULE,
                    "uses the io module as a value, so the guard cannot check"
                    " which of its names are used",
                )
            )
    return findings


def _disk_reason(name: str) -> str | None:
    if any(within(name, opener) for opener in FILE_OPENERS):
        return f"{name}, which opens a file by its path"
    if any(within(name, path) for path in PATH_CLASSES):
        return f"{name}, which reaches the file system; use PurePosixPath"
    if within(name, "io") and name != "io" and name.split(".")[1] not in IO_ALLOWED:
        return f"{name}; from io the core may use only {', '.join(sorted(IO_ALLOWED))}"
    return None


def _outermost_attributes(
    source: SourceFile,
) -> list[tuple[ast.Attribute, frozenset[str]]]:
    # The outermost attribute of a chain such as `io.open.__name__` names everything
    # below it, so only it is reported.
    aliases = import_aliases(source)
    attributes = [n for n in ast.walk(source.tree) if isinstance(n, ast.Attribute)]
    inner = {id(n.value) for n in attributes}
    return [
        (node, qualified_names(node, aliases))
        for node in attributes
        if id(node) not in inner
    ]
