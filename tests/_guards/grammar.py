# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The grammar gate: Harper checks the prose of every tracked text file.

Harper is a grammar and spelling checker, and `harper-ls` is its language
server. The editor and this gate run the same `harper-ls`, at the release
that `tests/_guards/harper.toml` pins, through the same proxy,
`_guards.harper_proxy`. The editor starts the proxy through
`.vscode/harper-ls`, which the `harper.path` setting names, and the gate
starts it directly, once it has found the server (see
`_guards.harper_release`). A `harper-ls` named in `HARPER_LS` runs instead,
and the gate warns when it is not the pinned release. The proxy builds Harper's
settings from `.vscode/settings.json` alone, so the editor and the gate apply
the same dialect, rules, dictionary, and exclusions, and they report the same
lints in the same places.

On its own, Harper reads the comments and docstrings of a Python file as plain
text, so it checks the code inside them. It spells out names in backticks,
ends a sentence at each dot of `module.name`, and reads a Google-style entry
such as `root: The repository root.` as a sentence that starts in lowercase.
The proxy instead hands Harper the Markdown that this module writes for the
file. It holds the comments and docstrings on their own lines, attribute
docstrings included, with each `Args`-style entry as a list item that starts
with its name in backticks and each doctest left out. For a TOML file, it
holds the comment lines, and not the values, which are code. Harper then
skips their code as it does in the docs, and the proxy maps each lint back to
the file's own line and column. A comment after a TOML value is not checked.

The References section of an ADR lists its sources as they are published:
their titles, in their own spelling, and their authors' names. Neither is our
prose, and neither may be respelled, so the Markdown of an ADR blanks every
line after its `## References` heading. The dictionary then holds only words
that we write.

The gate checks every Markdown, Python, and TOML file that git tracks, one at
a time in each of several proxies, and every lint fails it. Harper skips the
files that `harper.excludePatterns` names. Each lint is reported as
`path:line:column: Rule: `text`: message`, with the column counted in UTF-16
code units, as the editor counts it. The gate refuses settings that would let
the editor check differently: a `harper.path` other than the launcher, a
contributor's own dictionary, and an exclusion pattern that does not start
with `**/`, since Harper matches each against a file's absolute path. It also
refuses a Python file that does not parse, and a file whose text for Harper is
longer than `harper.maxFileLength`, which Harper would skip.
"""

import argparse
import ast
import concurrent.futures
import contextlib
import fnmatch
import io
import itertools
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import tokenize
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import IO, Any, override

from _guards import harper_release, lsp
from _guards.syntax import tracked_files

SETTINGS = PurePosixPath(".vscode/settings.json")
"""The editor settings that the gate and the proxy read."""

LAUNCHER = ".vscode/harper-ls"
"""The program that `harper.path` must name, which starts the proxy."""

PATTERNS = ("*.md", "*.py", "*.toml")
"""The files the gate checks, as `git ls-files` pathspecs."""

LANGUAGES = {".md": "markdown", ".py": "python", ".toml": "toml"}
"""The language identifier that VS Code gives each kind of file the gate checks."""

TIMEOUT = 120.0
"""The seconds to wait for any one answer from Harper once it has started,
such as the diagnostics of a file, and for the proxy to stop."""

START_TIMEOUT = 120.0
"""The seconds to wait for the proxy and `harper-ls` to start and answer
`initialize`.

It is apart from `TIMEOUT`, so that a test can shorten the wait for a file
without shortening the start, which a loaded machine can stretch past a
second."""

_PREFIX = "harper."
_LINTERS = "harper.linters."
_PERSONAL = frozenset({"harper.userDictPath", "harper.fileDictPath"})


class GrammarError(ValueError):
    """The gate cannot run as the settings say, or Harper did not answer."""


def strip_jsonc(text: str) -> str:
    """Remove the comments and trailing commas that VS Code allows in JSON.

    Args:
        text: JSON with `//` and `/* */` comments and trailing commas.

    Returns:
        The same document as strict JSON. Text inside strings is kept as it is.
    """
    out: list[str] = []
    position, length = 0, len(text)
    while position < length:
        char = text[position]
        if char == '"':
            end = position + 1
            while end < length and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[position : end + 1])
            position = end + 1
        elif text.startswith("//", position):
            position = text.find("\n", position)
            position = length if position == -1 else position
        elif text.startswith("/*", position):
            end = text.find("*/", position + 2)
            position = length if end == -1 else end + 2
        elif char in "]}":
            while out and out[-1].isspace():
                out.pop()
            if out and out[-1] == ",":
                out.pop()
            out.append(char)
            position += 1
        else:
            out.append(char)
            position += 1
    return "".join(out)


@dataclass(frozen=True, slots=True)
class Settings:
    """The Harper settings that the editor and the gate share.

    Attributes:
        values: Each Harper setting except `harper.path`, by its key without
            the `harper.` prefix, such as `dialect` or `linters.SpellCheck`.
        excluded: The glob patterns of the files Harper skips.
        max_file_length: The size in bytes above which Harper skips a file.
    """

    values: dict[str, object]
    excluded: tuple[str, ...]
    max_file_length: int

    def config(self, root: Path, scratch: Path) -> dict[str, Any]:
        """Return the settings object that `harper-ls` reads.

        It is nested as VS Code sends it. The workspace dictionary is named by
        its absolute path, and the user and file dictionaries point at an
        empty file and an empty directory, so that only the workspace
        dictionary applies.

        Args:
            root: The repository root.
            scratch: A directory that holds nothing else.

        Returns:
            The `harper-ls` section of the settings.
        """
        config: dict[str, Any] = {}
        for key, value in self.values.items():
            *parents, name = key.split(".")
            node = config
            for parent in parents:
                node = node.setdefault(parent, {})
            node[name] = value
        config["workspaceDictPath"] = str(root / str(config["workspaceDictPath"]))
        user = scratch / "user-dictionary.txt"
        user.touch()
        files = scratch / "file-dictionaries"
        files.mkdir(exist_ok=True)
        config["userDictPath"] = str(user)
        config["fileDictPath"] = str(files)
        return config


def _check_keys(flat: dict[str, object]) -> None:
    # Refuse a Harper setting that would let the editor check differently.
    for key, value in sorted(flat.items()):
        if not key.startswith(_PREFIX) or isinstance(value, dict):
            msg = f"{key}: write each Harper setting as one flat key, as VS Code does"
            raise GrammarError(msg)
        if key in _PERSONAL:
            msg = f"{key}: a contributor's own dictionary never applies"
            raise GrammarError(msg)
        if key.startswith(_LINTERS) and not isinstance(value, bool):
            msg = f"{key}: a rule is on or off, so set it to true or false"
            raise GrammarError(msg)
    if flat.get("harper.path") != LAUNCHER:
        msg = f"harper.path must be {LAUNCHER}, so the editor runs the gate's Harper"
        raise GrammarError(msg)


def parse_settings(text: str) -> Settings:
    """Read the Harper settings from the text of `.vscode/settings.json`.

    Args:
        text: The settings file, which may hold comments and trailing commas.

    Returns:
        The settings that the editor and the gate apply.

    Raises:
        GrammarError: If the file is not a JSON object, if a required setting
            is missing or of the wrong type, or if a setting would let the
            editor check differently from the gate.
    """
    try:
        document = json.loads(strip_jsonc(text))
    except json.JSONDecodeError as error:
        msg = f"{SETTINGS} is not valid JSON: {error}"
        raise GrammarError(msg) from error
    if not isinstance(document, dict):
        msg = f"{SETTINGS} must hold a JSON object"
        raise GrammarError(msg)
    flat = {key: value for key, value in document.items() if key.startswith("harper")}
    _check_keys(flat)
    dialect = flat.get("harper.dialect")
    dictionary = flat.get("harper.workspaceDictPath")
    excluded = flat.get("harper.excludePatterns", [])
    max_length = flat.get("harper.maxFileLength")
    if not isinstance(dialect, str) or not isinstance(dictionary, str):
        msg = "harper.dialect and harper.workspaceDictPath must both be set"
        raise GrammarError(msg)
    if not isinstance(excluded, list) or not all(isinstance(p, str) for p in excluded):
        msg = "harper.excludePatterns must be a list of glob patterns"
        raise GrammarError(msg)
    for pattern in excluded:
        if not pattern.startswith("**/"):
            # Harper matches a pattern against a file's absolute path.
            msg = f"harper.excludePatterns: start {pattern!r} with **/, as Harper needs"
            raise GrammarError(msg)
    if not isinstance(max_length, int) or isinstance(max_length, bool):
        msg = "harper.maxFileLength must be set to a number of bytes"
        raise GrammarError(msg)
    return Settings(
        values={
            key.removeprefix(_PREFIX): value
            for key, value in sorted(flat.items())
            if key != "harper.path"
        },
        excluded=tuple(str(pattern) for pattern in excluded),
        max_file_length=max_length,
    )


def is_excluded(path: PurePosixPath, patterns: Sequence[str]) -> bool:
    """Tell whether a glob pattern of the editor settings matches a path.

    Args:
        path: A path relative to the repository root.
        patterns: Glob patterns that start with `**/`, which also matches no
            folder.

    Returns:
        Whether any pattern matches the path.
    """
    text = str(path)
    return any(
        fnmatch.fnmatchcase(text, pattern)
        or (pattern.startswith("**/") and fnmatch.fnmatchcase(text, pattern[3:]))
        for pattern in patterns
    )


@dataclass(frozen=True, slots=True)
class Run:
    """Characters that the Markdown copies, unchanged, from a line of the file.

    Columns count UTF-16 code units, as the Language Server Protocol does.

    Attributes:
        prose: The first column in the Markdown line.
        source: The first column in the file's line.
        length: The number of columns.
    """

    prose: int
    source: int
    length: int


@dataclass(frozen=True, slots=True)
class Prose:
    """The Markdown that Harper reads in place of a file, line for line.

    Attributes:
        text: The Markdown, with one line for each line of the file.
        runs: For each line, the runs that it copies from the file's line of
            the same number, in order.
    """

    text: str
    runs: tuple[tuple[Run, ...], ...]

    def to_source(self, line: int, column: int, *, end: bool = False) -> int:
        """Map a column of the Markdown to the column of the file on its line.

        A column inside text that the Markdown adds, such as the backticks
        around an entry's name, maps to where the next copied run starts. A
        column where one run ends and the next starts maps to the next run
        when it starts a range, and to the run before when it ends one.

        Args:
            line: The 0-based line.
            column: The 0-based column in the Markdown.
            end: Whether the column ends a range.

        Returns:
            The 0-based column in the file.
        """
        runs = self.runs[line] if line < len(self.runs) else ()
        for run in runs:
            stop = run.prose + run.length
            if column < stop or (end and column == stop):
                return run.source + max(column - run.prose, 0)
        return runs[-1].source + runs[-1].length if runs else column

    def to_prose(self, line: int, column: int, *, end: bool = False) -> int:
        """Map a column of the file to the column of the Markdown on its line.

        A column inside text that the Markdown leaves out, such as an
        indentation, maps to where the next copied run starts. A column where
        two runs meet maps as in `to_source`.

        Args:
            line: The 0-based line.
            column: The 0-based column in the file.
            end: Whether the column ends a range.

        Returns:
            The 0-based column in the Markdown.
        """
        runs = self.runs[line] if line < len(self.runs) else ()
        for run in runs:
            stop = run.source + run.length
            if column < stop or (end and column == stop):
                return run.prose + max(column - run.source, 0)
        return runs[-1].prose + runs[-1].length if runs else 0


class _Line:
    # One Markdown line being written, with the runs it copies from its source.

    def __init__(self, source: str) -> None:
        self.source = source
        self.parts: list[str] = []
        self.runs: list[Run] = []
        self.width = 0

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.width += lsp.width(text)

    def copy(self, start: int, end: int) -> None:
        text = self.source[start:end]
        if text:
            source = lsp.width(self.source[:start])
            self.runs.append(Run(self.width, source, lsp.width(text)))
            self.add(text)


def _assemble(lines: Sequence[str], written: dict[int, _Line]) -> Prose:
    out = [written.get(number) for number in range(len(lines))]
    return Prose(
        "\n".join("".join(line.parts) if line else "" for line in out),
        tuple(tuple(line.runs) if line else () for line in out),
    )


_SECTION = re.compile(r"(?:Args|Arguments|Attributes|Raises|Returns|Yields|Examples):$")
_ENTRY = re.compile(r"(    )(\*{0,2}[A-Za-z_][\w.]*)((?: \([^)]*\))?):(\s|$)")
_MARKERS = ("noqa", "pragma:", "ty:", "type:", "REUSE-Ignore", "SPDX-")
_OPENING = re.compile(r"[rRbBuU]*(\"\"\"|'''|\"|')")


def _docstrings(tree: ast.Module) -> list[ast.Constant]:
    # The docstring of each module, class, and function, and each attribute
    # docstring: a string that follows an assignment, which mkdocstrings shows.
    nodes: list[ast.Constant] = []
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            statements = body[:1] + [
                after
                for before, after in itertools.pairwise(body)
                if isinstance(before, ast.Assign | ast.AnnAssign | ast.TypeAlias)
            ]
            nodes.extend(
                statement.value
                for statement in statements
                if isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            )
    return nodes


def _docstring_body(lines: Sequence[str], node: ast.Constant) -> list[tuple[int, int]]:
    # Each line of a docstring's text, as its line number and the column where
    # the text starts; the text ends where the line or the closing quote does.
    first, last = node.lineno - 1, (node.end_lineno or node.lineno) - 1
    start = len(lines[first].encode("utf-8")[: node.col_offset].decode("utf-8"))
    opening = _OPENING.match(lines[first], start)
    begin = opening.end() if opening else start
    return [(first, begin)] + [(number, 0) for number in range(first + 1, last + 1)]


def _margin(texts: Sequence[str]) -> str:
    # The whitespace that starts every line that is not blank, as
    # `textwrap.dedent` removes it.
    indents = [text[: len(text) - len(text.lstrip())] for text in texts if text.strip()]
    margin = indents[0] if indents else ""
    for indent in indents[1:]:
        while not indent.startswith(margin):
            margin = margin[:-1]
    return margin


def _docstring_lines(lines: Sequence[str], node: ast.Constant) -> dict[int, _Line]:
    # The docstring's lines as Markdown: dedented, with each entry of a
    # Google-style section as a list item and each doctest left out.
    body = _docstring_body(lines, node)
    last = (node.end_lineno or node.lineno) - 1
    end = node.end_col_offset or 0
    stop = len(lines[last].encode("utf-8")[:end].decode("utf-8"))
    quote = 3 if lines[last][:stop].endswith(('"""', "'''")) else 1
    texts = [
        lines[number][begin : stop - quote if number == last else None]
        for number, begin in body
    ]
    margin = _margin(texts[1:])
    first = texts[0]
    starts = [body[0][1] + len(first) - len(first.lstrip())]
    dedented = [first.strip()]
    for (_, begin), text in zip(body[1:], texts[1:], strict=True):
        starts.append(begin + len(margin))
        dedented.append(text[len(margin) :] if text.strip() else "")
    written: dict[int, _Line] = {}
    in_section = in_doctest = False
    for (number, _), base, text in zip(body, starts, dedented, strict=True):
        line = written[number] = _Line(lines[number])
        stripped = text.strip()
        if stripped.startswith((">>>", "...")) or (in_doctest and stripped):
            in_doctest = True
            continue
        in_doctest = False
        if _SECTION.fullmatch(text):
            in_section = True
        elif text and not text.startswith(" "):
            in_section = False
        entry = _ENTRY.match(text) if in_section else None
        if entry:
            stars = len(entry.group(2)) - len(entry.group(2).lstrip("*"))
            line.add("- `")
            line.copy(base + entry.start(2) + stars, base + entry.end(2))
            line.add("`")
            line.copy(base + entry.start(3), base + len(text))
        elif in_section and text.startswith("        "):
            lead = len(text) - len(text.lstrip())
            line.add("  ")
            line.copy(base + lead, base + lead + len(stripped))
        else:
            line.copy(base, base + len(text))
    return written


def python_prose(source: str) -> Prose:
    """Return a Python file's comments and docstrings as Markdown, line for line.

    Args:
        source: The Python source.

    Returns:
        Markdown with one line for each line of the source: a docstring line,
        a comment's text, or an empty line. Suppression comments, such as
        `# noqa` and `# pragma: no mutate`, and the SPDX header are left out.

    Raises:
        SyntaxError: If the source does not parse.
    """
    lines = source.split("\n")
    written: dict[int, _Line] = {}
    for node in _docstrings(ast.parse(source)):
        written.update(_docstring_lines(lines, node))
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        rest = token.string.lstrip("#")
        text = rest.strip()
        if text.startswith(("!", *_MARKERS)):
            continue
        number, column = token.start
        start = column + len(token.string) - len(rest.lstrip())
        line = written.get(number - 1)
        if line is None or not line.parts:
            line = written[number - 1] = _Line(lines[number - 1])
        elif text:
            # A comment after a docstring's closing quotes joins its text.
            line.add(" ")
        line.copy(start, start + len(text))
    return _assemble(lines, written)


def toml_prose(text: str) -> Prose:
    """Return the text of a TOML file's comment lines, line for line.

    Args:
        text: The TOML text.

    Returns:
        One line for each line of the text: a comment line's text, without
        its `#`, or an empty line. The REUSE markers are left out.
    """
    lines = text.split("\n")
    written: dict[int, _Line] = {}
    for number, source in enumerate(lines):
        rest = source.lstrip()
        if not rest.startswith("#"):
            continue
        comment = rest.lstrip("#")
        prose = comment.strip()
        if prose.startswith(_MARKERS):
            continue
        start = len(source) - len(comment.lstrip())
        line = written[number] = _Line(source)
        line.copy(start, start + len(prose))
    return _assemble(lines, written)


_ADR = re.compile(r"docs/adr/[0-9]{4}-[a-z0-9-]+\.md")
_REFERENCES = "## References"


def adr_prose(text: str) -> Prose:
    """Blank the references of an ADR, keeping every other line where it is.

    Args:
        text: The text of an ADR.

    Returns:
        The text, with each line after its `## References` heading empty.
    """
    lines = text.split("\n")
    stop = lines.index(_REFERENCES) + 1 if _REFERENCES in lines else len(lines)
    written: dict[int, _Line] = {}
    for number in range(stop):
        line = written[number] = _Line(lines[number])
        line.copy(0, len(lines[number]))
    return _assemble(lines, written)


def rewrite(path: PurePosixPath, text: str) -> Prose | None:
    """Return the Markdown that Harper reads in place of a file, if any.

    Args:
        path: The file, relative to the repository root.
        text: Its text.

    Returns:
        The Markdown of a Python file, a TOML file, or an ADR, or `None` for
        any other file, which Harper reads as it is.

    Raises:
        SyntaxError: If a Python file does not parse.
    """
    if path.suffix == ".py":
        return python_prose(text)
    if path.suffix == ".toml":
        return toml_prose(text)
    if _ADR.fullmatch(path.as_posix()):
        return adr_prose(text)
    return None


@dataclass(frozen=True, slots=True)
class Lint:
    """One lint that Harper reported.

    Attributes:
        path: The file, relative to the repository root.
        line: The 1-based line.
        column: The 1-based column, in UTF-16 code units.
        rule: The name of the Harper rule.
        text: The text that Harper flagged.
        message: What Harper says is wrong.
    """

    path: PurePath
    line: int
    column: int
    rule: str
    text: str
    message: str

    @override
    def __str__(self) -> str:
        """Format the lint as `path:line:column: rule: `text`: message`.

        Returns:
            The formatted lint, on one line.
        """
        where = f"{self.path}:{self.line}:{self.column}"
        return f"{where}: {self.rule}: `{' '.join(self.text.split())}`: {self.message}"


def to_lint(path: PurePath, text: str, diagnostic: lsp.Message) -> Lint:
    """Turn one of Harper's diagnostics into a lint.

    Args:
        path: The file, relative to the repository root.
        text: The file's text.
        diagnostic: The diagnostic, with a range in the file's own positions.

    Returns:
        The lint, quoting the text in its range.
    """
    lines = text.split("\n")
    start, end = diagnostic["range"]["start"], diagnostic["range"]["end"]
    first, last = start["line"], end["line"]
    begin = lsp.index(lines[first], start["character"])
    stop = lsp.index(lines[last], end["character"])
    if first == last:
        quoted = lines[first][begin:stop]
    else:
        middle = lines[first + 1 : last]
        quoted = "\n".join([lines[first][begin:], *middle, lines[last][:stop]])
    return Lint(
        path,
        first + 1,
        start["character"] + 1,
        str(diagnostic.get("code", "")),
        quoted,
        str(diagnostic["message"]),
    )


def _same(uri: str, other: str) -> bool:
    return urllib.parse.unquote(uri) == urllib.parse.unquote(other)


class Session:
    """One running proxy, to which the gate hands files one at a time."""

    def __init__(self, command: Sequence[str], root: Path) -> None:
        """Start the proxy and its `harper-ls` for a repository.

        Args:
            command: The command line that starts the proxy.
            root: The repository root.

        Raises:
            GrammarError: If the proxy does not start.
        """
        self._root = root.absolute()
        environment = dict(os.environ)
        tests = str(Path(__file__).resolve().parent.parent)
        paths = [tests, *filter(None, [environment.get("PYTHONPATH")])]
        environment["PYTHONPATH"] = os.pathsep.join(paths)
        # The proxy is our own module, started with our own arguments.
        # Its own process group lets `kill` stop `harper-ls` with it.
        self._process = subprocess.Popen(  # noqa: S603 - see the comment above
            command,
            cwd=self._root,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        assert self._process.stdin is not None
        assert self._process.stdout is not None
        self._outbox = lsp.Outbox(self._process.stdin)
        self._inbox: queue.SimpleQueue[lsp.Message | None] = queue.SimpleQueue()
        stdout = self._process.stdout
        self._reader = threading.Thread(target=lambda: self._read(stdout), daemon=True)
        self._reader.start()
        self._last_id = 0
        params = {
            "processId": os.getpid(),
            "rootUri": self._root.as_uri(),
            "capabilities": {"workspace": {"configuration": True}},
        }
        try:
            self._request("initialize", params, START_TIMEOUT)
        except GrammarError:
            self.kill()
            raise
        self._notify("initialized", {})

    def _read(self, stream: IO[bytes]) -> None:
        while (message := lsp.read_message(stream)) is not None:
            self._inbox.put(message)
        self._inbox.put(None)

    def _notify(self, method: str, params: object) -> None:
        self._outbox.send({"jsonrpc": "2.0", "method": method, "params": params})

    def _receive(self, doing: str, wait: float) -> lsp.Message:
        try:
            message = self._inbox.get(timeout=wait)
        except queue.Empty:
            msg = f"Harper did not answer within {wait:.0f} s while {doing}"
            raise GrammarError(msg) from None
        if message is None:
            msg = f"the Harper proxy stopped while {doing}"
            raise GrammarError(msg)
        if "id" in message and "method" in message:
            self._outbox.send({"jsonrpc": "2.0", "id": message["id"], "result": None})
        params = message.get("params") or {}
        if message.get("method") == "window/showMessage" and params.get("type") == 1:
            raise GrammarError(str(params.get("message")))
        return message

    def _request(self, method: str, params: object, wait: float) -> object:
        self._last_id += 1
        ident = self._last_id
        message = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}
        self._outbox.send(message)
        while True:
            answer = self._receive(f"waiting for {method}", wait)
            if answer.get("id") == ident and "method" not in answer:
                if "error" in answer:
                    msg = f"Harper refused {method}: {answer['error']}"
                    raise GrammarError(msg)
                return answer.get("result")

    def lint(self, path: PurePosixPath, text: str) -> list[lsp.Message]:
        """Check one file.

        Args:
            path: The file, relative to the repository root.
            text: Its text.

        Returns:
            Harper's diagnostics, with ranges in the file's own positions.
        """
        uri = (self._root / path).as_uri()
        document = {
            "uri": uri,
            "languageId": LANGUAGES.get(path.suffix, "plaintext"),
            "version": 1,
            "text": text,
        }
        self._notify("textDocument/didOpen", {"textDocument": document})
        while True:
            message = self._receive(f"checking {path}", TIMEOUT)
            params = message.get("params") or {}
            if message.get("method") == "textDocument/publishDiagnostics" and _same(
                params.get("uri", ""), uri
            ):
                break
        self._notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        return list(params["diagnostics"])

    def kill(self) -> None:
        """Stop the proxy and its `harper-ls` at once, after a failure."""
        self._kill_group()
        self._outbox.close(timeout=TIMEOUT)
        self._release()

    def _kill_group(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._process.pid, signal.SIGKILL)
        self._process.wait()

    def _release(self) -> None:
        # Close the proxy's output once everything it wrote has been read. A
        # process left holding the pipe would keep the reader, and a close,
        # waiting, so the stream is then left open.
        self._reader.join(timeout=TIMEOUT)
        if self._process.stdout is not None and not self._reader.is_alive():
            self._process.stdout.close()

    def close(self) -> None:
        """Shut Harper down and wait for the proxy to stop."""
        try:
            self._request("shutdown", None, TIMEOUT)
            self._notify("exit", None)
        finally:
            self._outbox.close(timeout=TIMEOUT)
            try:
                self._process.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                self._kill_group()
            self._release()


PROXY = ("-m", "_guards.harper_proxy")
"""The arguments with which the Python interpreter starts the proxy."""


def _proxy() -> list[str]:
    # The proxy in front of the `harper-ls` to run, found once for every
    # proxy, so that it is downloaded, and any warning given, only once.
    try:
        server = harper_release.resolve()
    except harper_release.HarperError as error:
        raise GrammarError(str(error)) from error
    if server.warning is not None:
        sys.stderr.write(f"grammar: warning: {server.warning}\n")
    return [sys.executable, *PROXY, server.executable, "--stdio"]


def _work(
    command: Sequence[str],
    root: Path,
    todo: "queue.SimpleQueue[PurePosixPath]",
    sessions: list[Session],
) -> list[Lint]:
    # Check files from the queue in one proxy until none is left.
    session = Session(command, root)
    sessions.append(session)
    lints: list[Lint] = []
    finished = False
    try:
        while True:
            try:
                path = todo.get_nowait()
            except queue.Empty:
                break
            text = (root / path).read_text(encoding="utf-8")
            lints += [to_lint(path, text, d) for d in session.lint(path, text)]
        finished = True
    finally:
        if not finished:
            session.kill()
    session.close()
    return lints


def read_prose(path: PurePosixPath, text: str) -> str:
    """Return the text that Harper reads for a file.

    Args:
        path: The file, relative to the repository root.
        text: Its text.

    Returns:
        The file's Markdown, or its own text if Harper reads it as it is.

    Raises:
        GrammarError: If a Python file does not parse, since Harper would
            then see no prose in it.
    """
    try:
        prose = rewrite(path, text)
    except (
        SyntaxError,
        ValueError,
        RecursionError,
        MemoryError,
        tokenize.TokenError,
    ) as error:
        msg = f"{path} does not parse, so Harper cannot read its prose: {error}"
        raise GrammarError(msg) from error
    return text if prose is None else prose.text


def check(
    root: Path, command: Sequence[str] | None = None, workers: int | None = None
) -> list[Lint]:
    """Check every tracked file that the gate covers.

    Args:
        root: The repository root.
        command: The command line that starts the proxy; by default, this
            interpreter runs `_guards.harper_proxy` in front of the pinned
            `harper-ls`, or the one that `HARPER_LS` names.
        workers: How many proxies check files at once; by default, one for
            each processor, up to eight.

    Returns:
        Every lint that Harper reports, by file and position.

    Raises:
        GrammarError: If the settings cannot be honored, if a Python file
            does not parse, if the text that Harper would read for a file is
            longer than `harper.maxFileLength`, if `harper-ls` cannot be had,
            or if Harper does not answer.
    """
    settings = parse_settings((root / SETTINGS).read_text(encoding="utf-8"))
    files = tracked_files(root, PATTERNS)
    for path in files:
        if is_excluded(path, settings.excluded):
            continue
        prose = read_prose(path, (root / path).read_text(encoding="utf-8"))
        if len(prose.encode("utf-8")) > settings.max_file_length:
            msg = f"{path}: Harper skips text longer than harper.maxFileLength"
            raise GrammarError(msg)
    if not files:
        return []
    todo: queue.SimpleQueue[PurePosixPath] = queue.SimpleQueue()
    for path in files:
        todo.put(path)
    count = min(workers or min(8, os.cpu_count() or 1), len(files))
    proxy = command or _proxy()
    sessions: list[Session] = []
    with concurrent.futures.ThreadPoolExecutor(count) as pool:
        futures = [
            pool.submit(lambda: _work(proxy, root, todo, sessions))
            for _ in range(count)
        ]
        found: list[Lint] = []
        try:
            for future in concurrent.futures.as_completed(futures):
                found += future.result()
        except BaseException:
            # A failure, or Ctrl-C, which reaches only the gate, stops every
            # proxy, so that the pool does not wait for the rest of the files.
            # The queue empties first: a worker adds its session before it takes
            # a file, so a proxy that is still starting finds nothing to check.
            with contextlib.suppress(queue.Empty):
                while True:
                    todo.get_nowait()
            for session in sessions.copy():
                session.kill()
            raise
    return sorted(found, key=lambda lint: (str(lint.path), lint.line, lint.column))


def main(argv: Sequence[str] | None = None) -> int:
    """Run Harper over the repository and report every lint.

    Args:
        argv: The command-line arguments, without the program name.

    Returns:
        The exit status: 0 if Harper found nothing, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        prog="python -m _guards.grammar", description=__doc__.split("\n")[0]
    )
    parser.add_argument("root", nargs="?", type=Path, default=Path())
    root = parser.parse_args(argv).root
    try:
        lints = check(root)
    except GrammarError as error:
        sys.stderr.write(f"grammar: {error}\n")
        return 1
    sys.stdout.writelines(f"{lint}\n" for lint in lints)
    if lints:
        sys.stdout.write(f"grammar: lints found: {len(lints)}\n")
    return 1 if lints else 0


if __name__ == "__main__":
    sys.exit(main())
