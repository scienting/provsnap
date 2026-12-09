# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""The Unicode-table guard: the pure core never reads the Unicode database.

Each Python release ships a newer Unicode database, and a function that reads
it can return a different result on a different interpreter. Python 3.12
carries Unicode 15.0 and Python 3.15 carries Unicode 17.0, and between them
`str.upper()` changes its result for `U+019B`. A hash computed through such a
function would depend on the interpreter, so the pure core does without them.

Rules, checked over the pure core, `src/provsnap/_core/`:

- `unicode-table-method`: no call to the methods `upper`, `lower`,
  `casefold`, `swapcase`, `title`, `capitalize`, `isupper`,
  `islower`, `istitle`, `isspace`, `isalpha`, `isalnum`,
  `isdigit`, `isdecimal`, `isnumeric`, `isidentifier`, or
  `isprintable`. Nor any reference through `str` to one of these or to
  a method in the next rule, as in `key=str.casefold`, because the method
  is called later with no separator.
- `unicode-whitespace-default`: no `split`, `rsplit`, `strip`,
  `lstrip`, or `rstrip` without an explicit separator or set of
  characters, and no `splitlines`. Their defaults split or strip at Unicode
  whitespace and line breaks.
- `unicodedata-import`: no import of `unicodedata`.
- `regex-without-ascii`: each call to `re.compile`, `search`, `match`,
  `fullmatch`, `split`, `findall`, `finditer`, `sub`, or `subn`
  has a bytes literal as its pattern, passes `re.ASCII` (or `re.A`) in its
  flags, or has a string literal pattern that opens with an inline flag group
  containing `a`, such as `(?a)` or `(?ai)`. Without the ASCII flag,
  `\w`, `\d`, `\s`, `\b`, and case-insensitive matching of a `str`
  pattern use the Unicode tables.
- `unicode-pattern-class`: no `pattern=` argument, as taken by pydantic's
  `Field`, `StringConstraints`, and `constr` and by pyarrow's kernels,
  whose pattern contains `\w`, `\d`, `\s`, `\b`, `\W`, `\D`,
  `\S`, `\B`, `\p`, `\P`, or a case-insensitive flag such as
  `(?i)`. Those engines (Rust's regex for pydantic, RE2 for pyarrow) match
  these by Unicode classes, and they have no `re.ASCII`: spell the class out
  in ASCII, such as `[0-9]`. The pattern must be a literal or a module-level
  constant assigned once, so that the guard can read it.
- `unicode-string-transform`: no `to_upper`, `to_lower`, or
  `strip_whitespace` keyword (pydantic's string constraints), and no
  `str_to_upper`, `str_to_lower`, or `str_strip_whitespace` setting in a
  `ConfigDict` call, a class's keywords, or a dict literal, unless its value
  is `False` or `None`.
- `unicode-strptime`: no `strptime`, which accepts non-ASCII digits, so
  that the Arabic-Indic digits for 2024 parse as the year 2024.
- `unicode-arrow-kernel`: no call to a pyarrow compute kernel named
  `utf8_*` or `*_regex*`, including through `call_function`, and no
  `ignore_case` keyword unless it is `False`.
- `unicode-url-type`: no pydantic URL or email type: `AnyUrl`,
  `HttpUrl`, and every other `*Url`, every `*Dsn`, `EmailStr`, and
  `NameEmail`, from `pydantic` or `pydantic_core`. They normalize hosts
  through IDNA and UTS 46 tables that change with the pydantic-core version:
  `https://\u00c9XAMPLE.\u01c5.org/a` becomes
  `https://xn--xample-9ua.xn--d-toa.org/a`. A URL in a hashed lock field is a
  plain `str` column, validated by an ASCII grammar.

`StringConstraints` is read by position as well as by keyword, so
`StringConstraints(True, True)`, which strips and uppercases, fails too.

Limits. Methods are matched by name alone, because the guard does not know a
receiver's type. `bytes.upper()` is ASCII-only and safe, but `x.upper()`
fails whatever `x` is, unless the receiver is a bytes literal or the name
`bytes` or `bytearray`. This errs toward a false positive. The fix is an
explicit ASCII mapping, such as `str.translate` with a table built from
`string.ascii_lowercase` and `string.ascii_uppercase`. For the same
reason, a pattern held in a variable needs `re.ASCII` even if it is bytes.

The guard does not see the Unicode database used inside other functions.
`int()`, `float()`, and `decimal.Decimal()` accept non-ASCII digits and
whitespace in a `str`; the `idna` codec normalizes; `string.capwords` and
`textwrap` call the methods above. Core code that parses text it did not
produce should check `str.isascii()` first. A method stored under another
name, `operator.methodcaller`, and `getattr` are not seen either.

The library rules are heuristic in the same way. `pattern=` is checked in
every call that passes it, whichever library the call goes to. `strptime`
and the pyarrow kernels are matched by name alone, whatever the receiver. The
string transforms are matched as keywords and dict keys, so settings assembled
in a variable and passed with `**` are not seen. A pattern that is neither a
literal nor a module constant fails rather than being trusted. A pyarrow
kernel named through anything but a literal `call_function` argument, and
any third-party function that reads the Unicode database by another name, are
not seen. A name counts as a module constant only if nothing else in the
module binds it, in any scope. The URL rule matches names imported from
pydantic, so a URL type that reaches the core through another module's
reexport is not seen.
"""

import ast
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

from _guards.syntax import (
    CORE,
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

TABLE_METHODS = frozenset(
    {
        "capitalize",
        "casefold",
        "isalnum",
        "isalpha",
        "isdecimal",
        "isdigit",
        "isidentifier",
        "islower",
        "isnumeric",
        "isprintable",
        "isspace",
        "istitle",
        "isupper",
        "lower",
        "swapcase",
        "title",
        "upper",
    }
)
"""Methods that read the Unicode database whatever their arguments."""

WHITESPACE_METHODS: Mapping[str, str | None] = {
    "lstrip": None,
    "rsplit": "sep",
    "rstrip": None,
    "split": "sep",
    "strip": None,
}
"""Methods that read the database only without a separator, mapped to the
separator's keyword name, or `None` if it is positional-only."""

LINE_BREAK_METHODS = frozenset({"splitlines"})
"""Methods that always split at the database's line breaks."""

REGEX_FLAGS_POSITION: Mapping[str, int] = {
    "compile": 1,
    "findall": 2,
    "finditer": 2,
    "fullmatch": 2,
    "match": 2,
    "search": 2,
    "split": 3,
    "sub": 4,
    "subn": 4,
}
"""The `re` functions, mapped to the position of their `flags` argument."""

ASCII_FLAGS = frozenset({"re.A", "re.ASCII", "re.RegexFlag.A", "re.RegexFlag.ASCII"})
"""The names of the ASCII flag."""

_INLINE_ASCII = re.compile(r"\(\?[aiLmsux]*a[aiLmsux]*\)", re.ASCII)
_ASCII_RECEIVERS = frozenset({"bytearray", "bytes"})
# Unbound references, as in `key=str.casefold`, are called later with no
# separator, so every flagged method counts.
_STR_REFERENCES = TABLE_METHODS | LINE_BREAK_METHODS | frozenset(WHITESPACE_METHODS)

UNICODE_ESCAPES = frozenset("<>BDPSWbdpsw")
"""The characters after a backslash that match by Unicode class in regex
engines; `\\<` and `\\>` are word boundaries in Rust's engine."""

_CASE_INSENSITIVE = re.compile(r"\(\?[A-Za-z-]*i[A-Za-z-]*[:)]", re.ASCII)

STRING_TRANSFORMS = frozenset(
    {
        "str_strip_whitespace",
        "str_to_lower",
        "str_to_upper",
        "strip_whitespace",
        "to_lower",
        "to_upper",
    }
)
"""Pydantic constraints and settings that change case or strip whitespace."""

STRING_CONSTRAINTS_FIELDS = (
    "strip_whitespace",
    "to_upper",
    "to_lower",
    "strict",
    "min_length",
    "max_length",
    "pattern",
    "ascii_only",
)
"""The fields of pydantic's `StringConstraints`, in their positional order."""

URL_MODULES = ("pydantic", "pydantic_core")
_URL_TYPE = re.compile(r"(?:\w*Url|\w*Dsn|EmailStr|NameEmail)", re.ASCII)


def find_unicode_table_violations(root: Path) -> list[Violation]:
    """Check the Unicode-table rules over `src/provsnap/_core/`.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies.
    """
    violations: list[Violation] = []
    for source in load_sources(root):
        if within(source.module, CORE):
            violations.extend(_check_source(source))
    return sort_violations(violations)


def _check_source(source: SourceFile) -> Iterator[Violation]:
    for statement in find_imports(source):
        if any(within(module, "unicodedata") for module in statement.modules):
            yield source.violation(
                statement.node,
                "unicodedata-import",
                "imports unicodedata, whose tables change between Python versions",
            )
    aliases = import_aliases(source)
    constants = _module_constants(source.tree)
    calls = [node for node in ast.walk(source.tree) if isinstance(node, ast.Call)]
    called = {id(call.func) for call in calls}
    for call in calls:
        yield from _check_call(source, call, aliases)
        yield from _check_library_call(source, call, aliases, constants)
    for node in ast.walk(source.tree):
        yield from _check_node(source, node, aliases)
        if (
            isinstance(node, ast.Attribute)
            and id(node) not in called
            and isinstance(node.value, ast.Name)
            and node.value.id == "str"
            and node.attr in _STR_REFERENCES
        ):
            yield source.violation(
                node,
                "unicode-table-method",
                f"refers to str.{node.attr}, which reads the Unicode database"
                " when it is called",
            )
    yield from _check_url_types(source, aliases)


def _check_call(
    source: SourceFile, call: ast.Call, aliases: Mapping[str, frozenset[str]]
) -> Iterator[Violation]:
    function = _regex_function(call.func, aliases)
    if function is not None:
        if not _regex_is_ascii(call, function, aliases):
            yield source.violation(
                call,
                "regex-without-ascii",
                f"calls re.{function}() without re.ASCII on a pattern that is not"
                " a bytes literal, so its character classes and case folding"
                " read the Unicode database; pass re.ASCII, open the pattern"
                " with (?a), or use a bytes pattern",
            )
        return
    func = call.func
    if not isinstance(func, ast.Attribute) or _is_ascii_receiver(func.value):
        return
    name = func.attr
    if name in TABLE_METHODS:
        yield source.violation(
            call,
            "unicode-table-method",
            f"calls {name}(), which reads the Unicode database",
        )
    elif name in LINE_BREAK_METHODS:
        yield source.violation(
            call,
            "unicode-whitespace-default",
            f"calls {name}(), which splits at Unicode line breaks; split at an"
            " explicit separator instead",
        )
    elif name in WHITESPACE_METHODS and not _has_separator(call, func, name):
        yield source.violation(
            call,
            "unicode-whitespace-default",
            f"calls {name}() without a separator, so it uses Unicode whitespace;"
            " pass the characters explicitly",
        )


def _regex_function(
    func: ast.expr, aliases: Mapping[str, frozenset[str]]
) -> str | None:
    for name in sorted(qualified_names(func, aliases)):
        module, _, function = name.rpartition(".")
        if module == "re" and function in REGEX_FLAGS_POSITION:
            return function
    return None


def _regex_is_ascii(
    call: ast.Call, function: str, aliases: Mapping[str, frozenset[str]]
) -> bool:
    if has_unpacking(call):
        return False
    pattern = argument(call, 0, "pattern")
    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, bytes):
        return True
    if (
        isinstance(pattern, ast.Constant)
        and isinstance(pattern.value, str)
        and _INLINE_ASCII.match(pattern.value)
    ):
        return True
    flags = argument(call, REGEX_FLAGS_POSITION[function], "flags")
    return flags is not None and any(
        qualified_names(node, aliases) & ASCII_FLAGS
        for node in ast.walk(flags)
        if isinstance(node, ast.expr)
    )


def _is_ascii_receiver(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, bytes)
    return isinstance(node, ast.Name) and node.id in _ASCII_RECEIVERS


def _has_separator(call: ast.Call, func: ast.Attribute, name: str) -> bool:
    if has_unpacking(call):
        return False
    # Called through the class, as in `str.split(text, ",")`, the first positional
    # argument is the string itself.
    offset = 1 if isinstance(func.value, ast.Name) and func.value.id == "str" else 0
    separator = argument(call, offset, WHITESPACE_METHODS[name])
    return separator is not None and not (
        isinstance(separator, ast.Constant) and separator.value is None
    )


def unicode_pattern_features(pattern: str) -> list[str]:
    r"""List what in a regular expression matches by Unicode class or case.

    Args:
        pattern: The pattern's source, such as `^\w+$`.

    Returns:
        Each Unicode escape, such as `\w`, in order, and `(?i)` if the
        pattern turns on case-insensitive matching anywhere. An escaped
        backslash, as in `\\w`, is a literal backslash and does not count.
    """
    features: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern[index] == "\\" and index + 1 < len(pattern):
            if pattern[index + 1] in UNICODE_ESCAPES:
                features.append(pattern[index : index + 2])
            index += 2
        else:
            index += 1
    if _CASE_INSENSITIVE.search(pattern):
        features.append("(?i)")
    return features


def _named_arguments(call: ast.Call) -> list[tuple[str, ast.expr]]:
    return [(k.arg, k.value) for k in call.keywords if k.arg is not None]


_NAMED_BINDINGS = (
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.ExceptHandler,
    ast.FunctionDef,
    ast.MatchAs,
    ast.MatchStar,
)


def _bindings(tree: ast.Module) -> dict[str, int]:
    # How many times each name is bound anywhere in the module, in any scope.
    counts: dict[str, int] = {}

    def bind(name: str | None) -> None:
        if name is not None:
            counts[name] = counts.get(name, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bind(node.id)
        elif isinstance(node, ast.arg):
            bind(node.arg)
        elif isinstance(node, _NAMED_BINDINGS):
            bind(node.name)
        elif isinstance(node, ast.alias):
            bind(node.asname or node.name.partition(".")[0])
    return counts


def _module_constants(tree: ast.Module) -> dict[str, str | bytes]:
    bindings = _bindings(tree)
    values: dict[str, list[ast.expr | None]] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(statement.value)
        elif isinstance(statement, ast.AnnAssign) and isinstance(
            statement.target, ast.Name
        ):
            values.setdefault(statement.target.id, []).append(statement.value)
    constants: dict[str, str | bytes] = {}
    for name, assigned in values.items():
        value = assigned[0]
        if (
            len(assigned) == 1
            and bindings.get(name) == 1
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str | bytes)
        ):
            constants[name] = value.value
    return constants


def _is_off(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value in {False, None}


def _function_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _is_arrow_kernel(name: str) -> bool:
    return name.startswith("utf8_") or "_regex" in name


def _check_library_call(
    source: SourceFile,
    call: ast.Call,
    aliases: Mapping[str, frozenset[str]],
    constants: Mapping[str, str | bytes],
) -> Iterator[Violation]:
    arguments = _named_arguments(call)
    if _function_name(call.func) == "StringConstraints" and call.args:
        # `StringConstraints` is a dataclass, so it also takes its fields by position.
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            yield source.violation(
                call,
                "unicode-string-transform",
                "unpacks the arguments of StringConstraints, so the guard cannot"
                " check its transforms",
            )
        arguments.extend(zip(STRING_CONSTRAINTS_FIELDS, call.args, strict=False))
    if _regex_function(call.func, aliases) is None:
        pattern = next((v for name, v in arguments if name == "pattern"), None)
        if pattern is not None:
            yield from _check_pattern(source, pattern, constants)
    for name, value in arguments:
        if name in STRING_TRANSFORMS and not _is_off(value):
            yield _transform_violation(source, value, name)
    yield from _check_arrow_call(source, call)


def _check_arrow_call(source: SourceFile, call: ast.Call) -> Iterator[Violation]:
    for keyword in call.keywords:
        if keyword.arg == "ignore_case" and not _is_off(keyword.value):
            yield source.violation(
                keyword.value,
                "unicode-arrow-kernel",
                "passes ignore_case=, which folds case with the Unicode tables",
            )
    name = _function_name(call.func)
    if name == "call_function" and call.args:
        first = call.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            name = first.value
    if name is not None and _is_arrow_kernel(name):
        yield source.violation(
            call,
            "unicode-arrow-kernel",
            f"calls the pyarrow kernel {name}, which works by Unicode classes or"
            " tables; use an ascii_ or binary kernel instead",
        )


def _check_pattern(
    source: SourceFile, pattern: ast.expr, constants: Mapping[str, str | bytes]
) -> Iterator[Violation]:
    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str | bytes):
        text = pattern.value
    elif isinstance(pattern, ast.Name) and pattern.id in constants:
        text = constants[pattern.id]
    else:
        yield source.violation(
            pattern,
            "unicode-pattern-class",
            "passes pattern= a value that is neither a literal nor a module"
            " constant, so the guard cannot check it for Unicode classes",
        )
        return
    features = unicode_pattern_features(text) if isinstance(text, str) else []
    if features:
        yield source.violation(
            pattern,
            "unicode-pattern-class",
            f"passes pattern= a pattern with {', '.join(features)}, which its"
            " regex engine matches by Unicode class or case folding; spell the"
            " characters out in ASCII, such as [0-9] or [A-Za-z]",
        )


def _transform_violation(source: SourceFile, node: ast.expr, name: str) -> Violation:
    return source.violation(
        node,
        "unicode-string-transform",
        f"sets {name}, which changes case or strips whitespace with the Unicode"
        " database",
    )


def _url_types(names: frozenset[str] | tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for name in names:
        module, _, last = name.rpartition(".")
        if any(within(module, root) for root in URL_MODULES) and (
            _URL_TYPE.fullmatch(last)
        ):
            found.append(name)
    return found


def _check_url_types(
    source: SourceFile, aliases: Mapping[str, frozenset[str]]
) -> Iterator[Violation]:
    reported: set[int] = set()
    for statement in find_imports(source):
        for name in _url_types(statement.modules):
            yield _url_violation(source, statement.node, name)
            reported.add(id(statement.node))
    attributes = [n for n in ast.walk(source.tree) if isinstance(n, ast.Attribute)]
    inner = {id(node.value) for node in attributes}
    for node in attributes:
        if id(node) not in inner:
            for name in _url_types(qualified_names(node, aliases)):
                yield _url_violation(source, node, name)


def _url_violation(
    source: SourceFile, node: ast.stmt | ast.expr, name: str
) -> Violation:
    return source.violation(
        node,
        "unicode-url-type",
        f"uses {name}, which normalizes hosts with IDNA tables that change with"
        " pydantic-core; store a URL as a str validated by an ASCII grammar",
    )


def _check_node(
    source: SourceFile, node: ast.AST, aliases: Mapping[str, frozenset[str]]
) -> Iterator[Violation]:
    if isinstance(node, ast.ClassDef):
        for keyword in node.keywords:
            if keyword.arg in STRING_TRANSFORMS and not _is_off(keyword.value):
                yield _transform_violation(source, keyword.value, keyword.arg)
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if (
                isinstance(key, ast.Constant)
                and key.value in STRING_TRANSFORMS
                and not _is_off(value)
            ):
                yield _transform_violation(source, value, str(key.value))
    elif (isinstance(node, ast.Attribute) and node.attr == "strptime") or (
        isinstance(node, ast.Name)
        and any(target.endswith(".strptime") for target in aliases.get(node.id, ()))
    ):
        yield source.violation(
            node,
            "unicode-strptime",
            "uses strptime, which accepts non-ASCII digits; parse the ASCII"
            " digits explicitly",
        )
