# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Parsing, import resolution, and the violation record shared by the AST guards.

The guards work on syntax alone. They see the names a file writes, not the
types or values those names have at run time, and each guard states what that
means for its own rule.
"""

import ast
import os
import shutil
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import override

SOURCE_ROOT = PurePosixPath("src")
"""The directory on `sys.path` for the package, relative to the repository."""

PACKAGE_DIR = SOURCE_ROOT / "provsnap"
"""The provsnap package, relative to the repository."""

PACKAGE = "provsnap"
"""The import name of the package."""

CORE = f"{PACKAGE}._core"
"""The pure core."""

REPOSITORY = Path(__file__).resolve().parents[2]
"""The repository that holds this package, whose policy files the guards read."""


@dataclass(frozen=True, slots=True)
class Violation:
    """One breach of a guard's rule.

    Attributes:
        path: The offending file, relative to the scanned root.
        line: The 1-based line of the offending code, or `None` when the
            violation concerns the whole file.
        rule: The short name of the rule that was broken.
        message: What is wrong, and how to fix it.
    """

    path: PurePosixPath
    line: int | None
    rule: str
    message: str

    @override
    def __str__(self) -> str:
        """Format the violation as `path:line: rule: message`.

        Returns:
            The formatted violation.
        """
        where = str(self.path) if self.line is None else f"{self.path}:{self.line}"
        return f"{where}: {self.rule}: {self.message}"


def tracked_files(root: Path, patterns: Sequence[str]) -> list[PurePosixPath]:
    """List the files that git tracks and that match any of some patterns.

    Args:
        root: A directory inside a git work tree, usually its root.
        patterns: `git ls-files` pathspecs, such as `*.md`.

    Returns:
        The path of every matching tracked file under `root` that exists,
        relative to `root`, in order.

    Raises:
        RuntimeError: If git is missing, or `root` is not in a working tree.
    """
    git = shutil.which("git")
    if git is None:
        msg = "listing tracked files needs git, which is not on PATH"
        raise RuntimeError(msg)
    # The command is git with fixed arguments and a directory from the caller.
    result = subprocess.run(  # noqa: S603 - see the comment above
        [git, "-C", str(root), "ls-files", "-z", "--", *patterns],
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", "replace").strip()
        msg = f"git ls-files failed in {root}: {error}"
        raise RuntimeError(msg)
    paths = (PurePosixPath(os.fsdecode(name)) for name in result.stdout.split(b"\0"))
    return sorted(path for path in paths if path.name and (root / path).is_file())


def sort_violations(violations: list[Violation]) -> list[Violation]:
    """Order violations by file, then line, then rule.

    Args:
        violations: The violations to order.

    Returns:
        A new, sorted list.
    """
    return sorted(
        violations,
        key=lambda v: (str(v.path), v.line or 0, v.rule, v.message),
    )


@dataclass(frozen=True, slots=True)
class SourceFile:
    """A parsed Python file and the module name it is imported under.

    Attributes:
        path: The file, relative to the scanned root.
        module: The dotted module name, such as `provsnap._core.canonical`.
        is_package: Whether the file is a package's `__init__.py`.
        tree: The parsed syntax tree.
    """

    path: PurePosixPath
    module: str
    is_package: bool
    tree: ast.Module

    @property
    def package(self) -> str:
        """The package that relative imports in this file start from."""
        return self.module if self.is_package else self.module.rpartition(".")[0]

    def violation(
        self, node: ast.stmt | ast.expr, rule: str, message: str
    ) -> Violation:
        """Build a violation located at a node of this file.

        Args:
            node: The offending statement or expression.
            rule: The short name of the broken rule.
            message: What is wrong, and how to fix it.

        Returns:
            The violation.
        """
        return Violation(self.path, node.lineno, rule, message)


def load_sources(
    root: Path,
    directory: PurePosixPath = PACKAGE_DIR,
    import_root: PurePosixPath = SOURCE_ROOT,
) -> list[SourceFile]:
    """Parse every Python file under a directory, in path order.

    Args:
        root: The repository root, or the root of a synthetic tree.
        directory: The directory to scan, relative to `root`. A missing
            directory has no files.
        import_root: The directory, relative to `root`, that is on
            `sys.path` when the files are imported. It fixes their module
            names.

    Returns:
        The parsed files.

    Raises:
        SyntaxError: If a file does not parse. The error names the file and line.
    """
    sources: list[SourceFile] = []
    for path in sorted((root / directory).rglob("*.py")):
        relative = PurePosixPath(path.relative_to(root).as_posix())
        parts = relative.relative_to(import_root).with_suffix("").parts
        is_package = parts[-1] == "__init__"
        module = ".".join(parts[:-1] if is_package else parts)
        tree = ast.parse(path.read_bytes(), filename=str(relative))
        sources.append(SourceFile(relative, module, is_package, tree))
    return sources


def within(module: str, prefix: str) -> bool:
    """Whether a dotted module name is a prefix module or lies inside it.

    Args:
        module: A dotted module name, such as `time` or `provsnap._net.policy`.
        prefix: A dotted module name, such as `provsnap._net`.

    Returns:
        `True` for the prefix itself and for any module below it, so
        `time` is within `time` but `timeit` is not.
    """
    return module == prefix or module.startswith(f"{prefix}.")


@dataclass(frozen=True, slots=True)
class ImportStatement:
    """What one import statement, or one dynamic import call, may import.

    Attributes:
        node: The `import` statement or the call.
        modules: Absolute dotted names that the statement may import. For
            `from a import b` these are `a` and `a.b`, because `b` may
            be a submodule or an attribute.
        from_module: For `from a import b`, the absolute name `a`;
            otherwise `None`.
        unresolved: Why the imported names could not be determined, such as a
            dynamic import of a computed name; `None` when they could.
    """

    node: ast.stmt | ast.expr
    modules: tuple[str, ...]
    from_module: str | None = None
    unresolved: str | None = None


def resolve_relative(module: str, level: int, package: str) -> str | None:
    """Resolve a possibly relative import the way the import system does.

    Args:
        module: The name after the leading dots, which may be empty.
        level: The number of leading dots; 0 for an absolute import.
        package: The package the importing file belongs to.

    Returns:
        The absolute dotted name, or `None` if the import would reach above
        the top-level package.
    """
    if level == 0:
        return module
    parts = package.split(".") if package else []
    if level - 1 >= len(parts):
        return None
    base = parts[: len(parts) - (level - 1)]
    return ".".join([*base, module] if module else base)


def find_imports(source: SourceFile) -> Iterator[ImportStatement]:
    """Yield every import in a file, including nested and dynamic ones.

    Imports inside functions, classes, `try` blocks, and `if TYPE_CHECKING:`
    blocks all count. Calls to `import_module` and `__import__` count when
    their arguments are literals; otherwise the statement is marked
    unresolved.

    Args:
        source: The parsed file.

    Yields:
        One record per `import` statement, `from` statement, or dynamic
        import call, in no particular order.
    """
    for node in ast.walk(source.tree):
        if isinstance(node, ast.Import):
            yield ImportStatement(node, tuple(alias.name for alias in node.names))
        elif isinstance(node, ast.ImportFrom):
            yield _from_import(node, source)
        elif isinstance(node, ast.Call):
            statement = _dynamic_import(node, source)
            if statement is not None:
                yield statement


_BEYOND_TOP = "the relative import reaches above the top-level package"


def _from_import(node: ast.ImportFrom, source: SourceFile) -> ImportStatement:
    base = resolve_relative(node.module or "", node.level, source.package)
    if base is None:
        return ImportStatement(node, (), unresolved=_BEYOND_TOP)
    names = tuple(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return ImportStatement(node, (base, *names), from_module=base)


def _dynamic_import(call: ast.Call, source: SourceFile) -> ImportStatement | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        name = func.attr
    elif isinstance(func, ast.Name):
        name = func.id
    else:
        return None
    if name not in {"import_module", "__import__"}:
        return None
    if has_unpacking(call):
        return _unresolved(call, "its arguments are unpacked from a variable")
    if name == "import_module":
        return _import_module(call, source)
    return _dunder_import(call, source)


def _unresolved(call: ast.Call, reason: str) -> ImportStatement:
    return ImportStatement(call, (), unresolved=reason)


def argument(call: ast.Call, index: int, keyword: str | None) -> ast.expr | None:
    """Find one argument of a call, given positionally or by keyword.

    The result is only meaningful for a call without starred arguments, which
    the caller checks with `has_unpacking`.

    Args:
        call: The call.
        index: The argument's 0-based position.
        keyword: The argument's keyword name, or `None` if it is
            positional-only.

    Returns:
        The argument's expression, or `None` if the call does not pass it.
    """
    if index < len(call.args):
        return call.args[index]
    if keyword is None:
        return None
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    return None


def has_unpacking(call: ast.Call) -> bool:
    """Whether a call unpacks `*args` or `**kwargs`, hiding its arguments.

    Args:
        call: The call.

    Returns:
        `True` if any positional argument is starred or any keyword
        argument is `**`-unpacked.
    """
    return any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        item.arg is None for item in call.keywords
    )


def _string(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _import_module(call: ast.Call, source: SourceFile) -> ImportStatement:
    name = _string(argument(call, 0, "name"))
    if name is None:
        return _unresolved(call, "the module name is not a string literal")
    level = len(name) - len(name.lstrip("."))
    if level == 0:
        return ImportStatement(call, (name,))
    package_node = argument(call, 1, "package")
    package = _string(package_node)
    if isinstance(package_node, ast.Name) and package_node.id == "__package__":
        package = source.package
    if package is None:
        return _unresolved(call, "a relative module name needs a literal package")
    resolved = resolve_relative(name[level:], level, package)
    if resolved is None:
        return _unresolved(call, _BEYOND_TOP)
    return ImportStatement(call, (resolved,))


def _dunder_import(call: ast.Call, source: SourceFile) -> ImportStatement:
    # The arguments are `name`, `globals`, `locals`, `fromlist`, and `level`, in
    # order.
    name = _string(argument(call, 0, "name"))
    level = _integer(argument(call, 4, "level"), default=0)
    if name is None or level is None:
        return _unresolved(call, "the module name or level is not a literal")
    base = resolve_relative(name, level, source.package)
    if base is None:
        return _unresolved(call, _BEYOND_TOP)
    names = _literal_names(argument(call, 3, "fromlist"))
    if names is None:
        return _unresolved(call, "the fromlist is not a literal list of names")
    submodules = tuple(f"{base}.{item}" for item in names if item != "*")
    return ImportStatement(
        call, (base, *submodules), from_module=base if names else None
    )


def _integer(node: ast.expr | None, default: int) -> int | None:
    if node is None:
        return default
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _literal_names(node: ast.expr | None) -> tuple[str, ...] | None:
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return ()
    if not isinstance(node, ast.List | ast.Tuple):
        return None
    names = tuple(_string(element) for element in node.elts)
    if any(name is None for name in names):
        return None
    return tuple(name for name in names if name is not None)


def import_aliases(source: SourceFile) -> dict[str, frozenset[str]]:
    """Map each name that an import binds in a file to what it may refer to.

    The map is for the whole file and ignores scope, so a name bound by two
    imports maps to both targets. Relative imports are left out, because no
    rule needs them.

    Args:
        source: The parsed file.

    Returns:
        For `import a.b` the name `a` maps to `a`; for `import a.b as c`
        the name `c` maps to `a.b`; for `from a import b as c` the name
        `c` maps to `a.b`.
    """
    aliases: dict[str, set[str]] = {}
    for node in ast.walk(source.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is None:
                    top = alias.name.partition(".")[0]
                    aliases.setdefault(top, set()).add(top)
                else:
                    aliases.setdefault(alias.asname, set()).add(alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
        ):
            for alias in node.names:
                if alias.name != "*":
                    bound = alias.asname or alias.name
                    aliases.setdefault(bound, set()).add(f"{node.module}.{alias.name}")
    return {name: frozenset(targets) for name, targets in aliases.items()}


def qualified_names(
    node: ast.expr, aliases: Mapping[str, frozenset[str]]
) -> frozenset[str]:
    """The dotted names that an expression such as `a.b.c` may refer to.

    Args:
        node: The expression, usually the function of a call.
        aliases: The file's import aliases, from `import_aliases`.

    Returns:
        The possible dotted names, with the leading name replaced by what the
        file imported under it; empty if the expression is not a dotted name.
    """
    attributes: list[str] = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return frozenset()
    suffix = "".join(f".{attribute}" for attribute in reversed(attributes))
    roots = aliases.get(node.id, frozenset({node.id}))
    return frozenset(root + suffix for root in roots)
