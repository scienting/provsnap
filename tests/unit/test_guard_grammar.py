# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the grammar gate in `tests/_guards/grammar.py`.

Harper itself runs only in the gate's own environment, so these tests run the
real proxy in front of a fake `harper-ls`, `_guards.fake_harper`, which flags
each `teh`.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from _guards import grammar
from _guards.grammar import (
    GrammarError,
    Lint,
    Prose,
    Settings,
    adr_prose,
    check,
    is_excluded,
    parse_settings,
    python_prose,
    rewrite,
    strip_jsonc,
    to_lint,
    toml_prose,
)
from _guards.synthetic import write_tree

_SETTINGS = """{
    // Comments and trailing commas are allowed, as in VS Code.
    "editor.rulers": [88],
    "harper.path": ".vscode/harper-ls",
    "harper.dialect": "American", /* inline */
    "harper.workspaceDictPath": ".harper-dictionary.txt",
    "harper.excludePatterns": ["**/CHANGELOG.md",],
    "harper.maxFileLength": 1000,
    "harper.diagnosticSeverity": "warning",
    "harper.linters.SpellCheck": true,
    "harper.linters.ExpandArgument": false,
}
"""


def test_comments_and_trailing_commas_are_removed_outside_strings() -> None:
    """Text inside a string survives, even when it looks like a comment."""
    text = '{"a": "// no", "b": "/* no */", "c": [1, 2,], /* x */ "d": "\\"",}'
    assert json.loads(strip_jsonc(text)) == {
        "a": "// no",
        "b": "/* no */",
        "c": [1, 2],
        "d": '"',
    }


def test_the_shared_settings_are_read() -> None:
    """Every Harper setting but the launcher is kept, and others are ignored."""
    assert parse_settings(_SETTINGS) == Settings(
        values={
            "diagnosticSeverity": "warning",
            "dialect": "American",
            "excludePatterns": ["**/CHANGELOG.md"],
            "linters.ExpandArgument": False,
            "linters.SpellCheck": True,
            "maxFileLength": 1000,
            "workspaceDictPath": ".harper-dictionary.txt",
        },
        excluded=("**/CHANGELOG.md",),
        max_file_length=1000,
    )


def test_harper_gets_the_settings_nested_with_only_the_workspace_dictionary(
    tmp_path: Path,
) -> None:
    """The settings nest as VS Code sends them, and no personal dictionary applies."""
    config = parse_settings(_SETTINGS).config(Path("/repo"), tmp_path)
    assert config == {
        "diagnosticSeverity": "warning",
        "dialect": "American",
        "excludePatterns": ["**/CHANGELOG.md"],
        "linters": {"ExpandArgument": False, "SpellCheck": True},
        "maxFileLength": 1000,
        "workspaceDictPath": "/repo/.harper-dictionary.txt",
        "userDictPath": str(tmp_path / "user-dictionary.txt"),
        "fileDictPath": str(tmp_path / "file-dictionaries"),
    }
    assert (tmp_path / "user-dictionary.txt").read_text() == ""
    assert not any((tmp_path / "file-dictionaries").iterdir())


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('"harper.path": ".vscode/harper-ls",', "", r"harper\.path must be"),
        ('".vscode/harper-ls"', '"harper-ls"', r"harper\.path must be"),
        ('"editor.rulers": [88]', '"harper.userDictPath": "a.txt"', "own dictionary"),
        ('"editor.rulers": [88]', '"harper.fileDictPath": "d"', "own dictionary"),
        ('SpellCheck": true', 'SpellCheck": "on"', "true or false"),
        ('"editor.rulers": [88]', '"harper": {}', "one flat key"),
        ('"editor.rulers": [88]', '"harper.markdown": {}', "one flat key"),
        ('["**/CHANGELOG.md",]', '"**/CHANGELOG.md"', "list of glob patterns"),
        ('["**/CHANGELOG.md",]', '["docs/*.md"]', r"start 'docs/\*\.md' with \*\*/"),
        ('"harper.maxFileLength": 1000', '"harper.maxFileLength": true', "bytes"),
    ],
)
def test_a_setting_that_would_let_the_editor_differ_is_refused(
    old: str, new: str, message: str
) -> None:
    """The editor may never check more or less than the gate."""
    assert old in _SETTINGS
    with pytest.raises(GrammarError, match=message):
        parse_settings(_SETTINGS.replace(old, new))


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        "{",
        '{"harper.path": ".vscode/harper-ls", "harper.dialect": "American"}',
        '{"harper.path": ".vscode/harper-ls", "harper.maxFileLength": 1}',
    ],
)
def test_settings_that_are_not_a_complete_object_are_refused(text: str) -> None:
    """A file that is not JSON, not an object, or incomplete is an error."""
    with pytest.raises(GrammarError):
        parse_settings(text)


@pytest.mark.parametrize(
    "path", ["CHANGELOG.md", "docs/CHANGELOG.md", "docs/spec/vectors.md"]
)
def test_exclude_patterns_match_as_in_the_editor(path: str) -> None:
    """A leading `**/` matches any folders, or none."""
    patterns = ("**/CHANGELOG.md", "**/spec/*.md")
    assert is_excluded(PurePosixPath(path), patterns)
    assert not is_excluded(PurePosixPath("README.md"), patterns)


def _copies_hold(source: str, prose: Prose) -> None:
    # Every run copies its characters unchanged, at the columns it names.
    for source_line, prose_line, runs in zip(
        source.split("\n"), prose.text.split("\n"), prose.runs, strict=True
    ):
        for run in runs:
            copied = prose_line[run.prose : run.prose + run.length]
            assert copied == source_line[run.source : run.source + run.length]


_PYTHON = '''#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Scienting
"""Summary line.

Args:
    root: The root.
    *names: The names, which wrap
        onto a second line.

Examples:
    >>> f(1)
    True

A last paragraph.
"""

x = 1  # A trailing comment.
y = 2  # noqa: E501 - a suppression is not prose
# A list is empty: a marker inside a comment does not hide it.
'''


def test_python_prose_keeps_each_line_in_place() -> None:
    """Docstrings and comments keep their line numbers, and code becomes blank."""
    prose = python_prose(_PYTHON)
    assert prose.text.split("\n") == [
        "",
        "",
        "Summary line.",
        "",
        "Args:",
        "- `root`: The root.",
        "- `names`: The names, which wrap",
        "  onto a second line.",
        "",
        "Examples:",
        "",
        "",
        "",
        "A last paragraph.",
        "",
        "",
        "A trailing comment.",
        "",
        "A list is empty: a marker inside a comment does not hide it.",
        "",
    ]
    _copies_hold(_PYTHON, prose)


def test_a_column_maps_between_the_python_file_and_its_prose() -> None:
    """A lint's column in the Markdown is the column of the same text in the file."""
    prose = python_prose(_PYTHON)
    assert prose.text.split("\n")[5].index("The root") == 10
    assert prose.to_source(5, 10) == _PYTHON.split("\n")[5].index("The root")
    assert prose.to_source(5, 0) == 4
    assert prose.to_prose(5, 4) == 3
    assert prose.to_source(16, 2) == _PYTHON.split("\n")[16].index("trailing")
    assert prose.to_prose(16, 0) == 0
    assert prose.to_source(16, 99) == len(_PYTHON.split("\n")[16])
    assert prose.to_prose(16, 99) == len("A trailing comment.")
    assert prose.to_source(0, 7) == 7
    assert prose.to_prose(0, 7) == 0


_ATTRIBUTES = '''"""A module."""

LIMIT = 3
"""The limit, which a reader of the docs sees."""

SIZE: int = 4
r"""The size, in a raw string."""

type Alias = int
"""An alias."""


class Box:
    """A box."""

    width = 1
    \'\'\'The width.\'\'\'

    def __init__(self) -> None:
        """Start empty."""
        self.items = []
        "The items, in a single-quoted string."
        print("not a docstring")
        "Nor this one, which follows a call."
'''


def test_a_comment_after_a_docstring_joins_its_line() -> None:
    """A comment on a docstring's last line does not hide the docstring's text."""
    source = 'X = 1\n"""The limit."""  # Kept low.\nY = 2\n"""Last."""  # noqa: D300\n'
    prose = python_prose(source)
    assert prose.text.split("\n") == ["", "The limit. Kept low.", "", "Last.", ""]
    _copies_hold(source, prose)
    assert prose.to_source(1, 11) == source.split("\n")[1].index("Kept")


def test_a_column_where_two_runs_meet_maps_by_the_end_it_is() -> None:
    """A range starts at the next run and ends at the run before."""
    source = '"""Docs.\n\nArgs:\n    name: The name.\n"""\n'
    prose = python_prose(source)
    assert prose.text.split("\n")[3] == "- `name`: The name."
    assert prose.to_source(3, 7) == 8
    assert prose.to_source(3, 7, end=True) == 8
    assert prose.to_source(3, 8) == 8
    assert prose.to_prose(3, 8) == 8
    assert prose.to_prose(3, 8, end=True) == 7
    assert prose.to_prose(3, 4) == 3


def test_attribute_docstrings_are_prose() -> None:
    """A string after an assignment is a docstring that mkdocstrings shows."""
    lines = python_prose(_ATTRIBUTES).text.split("\n")
    assert [line for line in lines if line] == [
        "A module.",
        "The limit, which a reader of the docs sees.",
        "The size, in a raw string.",
        "An alias.",
        "A box.",
        "The width.",
        "Start empty.",
        "The items, in a single-quoted string.",
    ]
    _copies_hold(_ATTRIBUTES, python_prose(_ATTRIBUTES))


def test_columns_count_utf16_units_before_a_comment() -> None:
    """A character outside the Basic Multilingual Plane takes two columns."""
    source = 'x = "\U0001d4b3"  # A comment.\n'
    prose = python_prose(source)
    assert prose.text == "A comment.\n"
    assert prose.to_source(0, 2) == len('x = "\U0001d4b3"  # A ') + 1


def test_a_python_file_that_does_not_parse_is_an_error() -> None:
    """The caller decides what Harper sees while a file is broken."""
    with pytest.raises(SyntaxError):
        python_prose('"""Unclosed.\n')


_RECORD = "# ADR 0001: A Title\n\nOur text.\n\n## References\n\n1. Colour, by Smith.\n"


def test_adr_prose_blanks_only_the_references() -> None:
    """Every line after the References heading is empty, and no line moves."""
    prose = adr_prose(_RECORD)
    assert prose.text == "# ADR 0001: A Title\n\nOur text.\n\n## References\n\n\n"
    assert prose.to_source(2, 4) == 4
    _copies_hold(_RECORD, prose)
    page = "# A Page\n\nNo references.\n"
    assert adr_prose(page).text == page


def test_toml_prose_keeps_only_comment_lines() -> None:
    """Values are code, so only whole-line comments are read, in place."""
    text = '# A comment.\nkey = "A value. with text"  # After a value.\n  # Indented.\n'
    prose = toml_prose(text)
    assert prose.text == "A comment.\n\nIndented.\n"
    assert prose.to_source(2, 0) == 4
    _copies_hold(text, prose)
    assert toml_prose("# REUSE-IgnoreStart\nx = 1\n").text == "\n\n"
    assert toml_prose("# Its type: a list.\n").text == "Its type: a list.\n"


def test_each_kind_of_file_gets_its_own_prose() -> None:
    """Python, TOML, and ADRs are rewritten; any other file is read as it is."""
    assert rewrite(PurePosixPath("a.py"), "x = 1  # Hi.\n") == python_prose(
        "x = 1  # Hi.\n"
    )
    assert rewrite(PurePosixPath("a.toml"), "# Hi.\n") == toml_prose("# Hi.\n")
    adr = PurePosixPath("docs/adr/0001-a-title.md")
    assert rewrite(adr, _RECORD) == adr_prose(_RECORD)
    assert rewrite(PurePosixPath("docs/b.md"), _RECORD) is None
    assert rewrite(PurePosixPath("docs/adr/README.md"), _RECORD) is None


def test_a_lint_quotes_its_text_on_one_line() -> None:
    """Text that Harper flags across lines is joined, and columns count UTF-16."""
    text = "One \U0001d4b3 two\n  three.\n"
    diagnostic = {
        "range": {
            "start": {"line": 0, "character": 7},
            "end": {"line": 1, "character": 7},
        },
        "code": "LongSentences",
        "message": "m",
    }
    lint = to_lint(PurePosixPath("a.md"), text, diagnostic)
    assert lint == Lint(
        PurePosixPath("a.md"), 1, 8, "LongSentences", "two\n  three", "m"
    )
    assert str(lint) == "a.md:1:8: LongSentences: `two three`: m"


def _repository(root: Path, files: dict[str, str]) -> Path:
    git = shutil.which("git")
    assert git is not None
    write_tree(root, files)
    for arguments in (["init", "--quiet"], ["add", "--", *files]):
        # git with fixed arguments, run on files the test wrote.
        subprocess.run(  # noqa: S603 - see the comment above
            [git, "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            timeout=60,
        )
    return root


@pytest.fixture(autouse=True)
def no_real_harper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point `HARPER_LS` at nothing, so that no test downloads or runs Harper.

    Returns:
        The missing `harper-ls`.
    """
    missing = tmp_path / "no-harper-ls"
    monkeypatch.setenv("HARPER_LS", str(missing))
    return missing


@pytest.fixture
def fake_harper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point `HARPER_LS` at a fake `harper-ls`, for the gate to run.

    Returns:
        The directory that holds it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "harper-ls"
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m _guards.fake_harper "$@"\n'
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("HARPER_LS", str(launcher))
    return bin_dir


def test_check_lints_every_tracked_file_through_the_proxy(
    tmp_path: Path, fake_harper: Path
) -> None:
    """Tracked Markdown, Python, and TOML files reach Harper, which sees prose only."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo",
        {
            ".vscode/settings.json": _SETTINGS,
            "README.md": "Fix teh text.\n",
            "a.py": '"""Docs.\n\nArgs:\n    teh: Is teh name.\n"""\n\nteh = 1  # teh\n',
            "b.toml": 'teh = "teh"\n  # On teh line.\n',
            "c.yml": "teh: 1\n",
            "docs/adr/0001-a-title.md": "# ADR 0001\n\n## References\n\nteh\n",
        },
    )
    lints = check(root, workers=2)
    assert [str(lint) for lint in lints] == [
        "README.md:1:5: SpellCheck: `teh`: teh in markdown (American)",
        "a.py:4:5: SpellCheck: `teh`: teh in markdown (American)",
        "a.py:4:13: SpellCheck: `teh`: teh in markdown (American)",
        "a.py:7:12: SpellCheck: `teh`: teh in markdown (American)",
        "b.toml:2:8: SpellCheck: `teh`: teh in markdown (American)",
    ]


def test_a_file_the_editor_would_skip_is_refused(tmp_path: Path) -> None:
    """Text that Harper would skip for its size must not pass the gate."""
    root = _repository(
        tmp_path,
        {
            ".vscode/settings.json": _SETTINGS,
            "big.md": "x" * 2000,
            "CHANGELOG.md": "x" * 2000,
        },
    )
    with pytest.raises(GrammarError, match=r"big\.md: Harper skips text longer"):
        check(root)


def test_the_size_limit_applies_to_the_text_harper_reads(tmp_path: Path) -> None:
    """A long Python file with little prose is within the limit."""
    root = _repository(
        tmp_path,
        {".vscode/settings.json": _SETTINGS, "a.py": "x = 1\n" * 400},
    )
    assert check(root, command=[sys.executable, "-m", "_guards.fake_harper"]) == []


def test_a_python_file_that_does_not_parse_fails_the_gate(tmp_path: Path) -> None:
    """Harper would see no prose in it, so the gate cannot pass it."""
    root = _repository(
        tmp_path, {".vscode/settings.json": _SETTINGS, "bad.py": "# teh\nx = (\n"}
    )
    with pytest.raises(GrammarError, match=r"bad\.py does not parse"):
        check(root)


def test_a_tree_with_no_files_to_check_passes(tmp_path: Path) -> None:
    """With nothing to check, no proxy starts."""
    root = _repository(
        tmp_path, {".vscode/settings.json": _SETTINGS, "c.yml": "x: 1\n"}
    )
    assert check(root, command=["/nonexistent/proxy"]) == []


def test_a_proxy_that_does_not_start_is_an_error(tmp_path: Path) -> None:
    """A proxy that stops before it answers fails the gate with a message."""
    root = _repository(
        tmp_path, {".vscode/settings.json": _SETTINGS, "README.md": "x\n"}
    )
    with pytest.raises(GrammarError, match="proxy stopped"):
        check(root, command=[sys.executable, "-c", "pass"])


def test_harper_that_does_not_answer_is_an_error(
    tmp_path: Path, fake_harper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate waits a bounded time for each file."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo", {".vscode/settings.json": _SETTINGS, "silent.md": "x\n"}
    )
    pids = tmp_path / "pids"
    monkeypatch.setenv("FAKE_HARPER_PIDS", str(pids))
    # Only the wait for a file is short: the start keeps its own wait, which a
    # loaded machine can stretch past a second.
    monkeypatch.setattr(grammar, "TIMEOUT", 1.0)
    with pytest.raises(GrammarError, match=r"did not answer .* checking silent\.md"):
        check(root)
    [pid] = map(int, pids.read_text().split())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.05)
    assert not _alive(pid), "the gate left harper-ls running"


def test_harper_that_does_not_start_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate waits a bounded time of its own for Harper to start."""
    never_answers = "import sys, time\nsys.stdin.buffer.read(1)\ntime.sleep(3600)\n"
    monkeypatch.setattr(grammar, "START_TIMEOUT", 1.0)
    monkeypatch.setattr(grammar, "TIMEOUT", 2.0)
    with pytest.raises(
        GrammarError,
        match=r"^Harper did not answer within 1 s while waiting for initialize$",
    ):
        grammar.Session([sys.executable, "-c", never_answers], tmp_path)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_one_failure_stops_every_proxy(
    tmp_path: Path, fake_harper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate stops at once, without waiting on the other proxies' files."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo",
        {".vscode/settings.json": _SETTINGS, "error.md": "x\n", "silent.md": "x\n"},
    )
    monkeypatch.setattr(grammar, "TIMEOUT", 60.0)
    started = time.monotonic()
    with pytest.raises(GrammarError, match="the fake failed"):
        check(root, workers=2)
    assert time.monotonic() - started < 30


def test_a_proxy_that_ignores_shutdown_is_killed_with_its_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy that never answers `shutdown` is stopped, `harper-ls` and all."""
    pid_file = tmp_path / "child"
    script = (
        "import subprocess, sys, time\n"
        "from _guards import lsp\n"
        "sleep = [sys.executable, '-c', 'import time; time.sleep(3600)']\n"
        "child = subprocess.Popen(sleep)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "message = lsp.read_message(sys.stdin.buffer)\n"
        "answer = {'jsonrpc': '2.0', 'id': message['id'], 'result': {}}\n"
        "sys.stdout.buffer.write(lsp.encode(answer))\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(3600)\n"
    )
    session = grammar.Session([sys.executable, "-c", script], tmp_path)
    monkeypatch.setattr(grammar, "TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(GrammarError, match="waiting for shutdown"):
        session.close()
    assert time.monotonic() - started < 10
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _alive(child):
        time.sleep(0.05)
    assert not _alive(child), "the gate left the proxy's child running"


def test_an_error_that_the_proxy_shows_fails_the_gate(
    tmp_path: Path, fake_harper: Path
) -> None:
    """A message such as unreadable settings stops the gate."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo", {".vscode/settings.json": _SETTINGS, "error.md": "x\n"}
    )
    with pytest.raises(GrammarError, match="the fake failed"):
        check(root)


def test_main_reports_each_lint_and_fails(
    tmp_path: Path, fake_harper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command line prints one line per lint and a count, and exits 1."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo", {".vscode/settings.json": _SETTINGS, "README.md": "teh\n"}
    )
    assert grammar.main([str(root)]) == 1
    assert capsys.readouterr().out == (
        "README.md:1:1: SpellCheck: `teh`: teh in markdown (American)\n"
        "grammar: lints found: 1\n"
    )


def test_main_passes_a_clean_tree(
    tmp_path: Path, fake_harper: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No lint means exit 0 and no output."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo", {".vscode/settings.json": _SETTINGS, "README.md": "x\n"}
    )
    assert grammar.main([str(root)]) == 0
    assert capsys.readouterr().out == ""


def test_the_gate_warns_when_harper_ls_is_not_the_pinned_release(
    tmp_path: Path,
    fake_harper: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A `harper-ls` from `HARPER_LS` runs, with one warning for the whole gate."""
    assert fake_harper.is_dir()
    root = _repository(
        tmp_path / "repo",
        {".vscode/settings.json": _SETTINGS, "a.md": "x\n", "b.md": "y\n"},
    )
    monkeypatch.setenv("FAKE_HARPER_VERSION", "9.9.9")
    assert check(root, workers=2) == []
    error = capsys.readouterr().err
    assert error.count("warning") == 1
    assert "grammar: warning: HARPER_LS names harper-ls 9.9.9, not the pinned" in error


def test_a_harper_ls_that_cannot_be_had_fails_the_gate(
    tmp_path: Path, no_real_harper: Path
) -> None:
    """The gate reports why it has no `harper-ls`, before it starts a proxy."""
    root = _repository(
        tmp_path / "repo", {".vscode/settings.json": _SETTINGS, "README.md": "x\n"}
    )
    with pytest.raises(GrammarError, match=f"HARPER_LS names {no_real_harper}"):
        check(root)


def test_main_reports_a_gate_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Settings the gate cannot honor fail with a message, not a traceback."""
    root = _repository(tmp_path, {".vscode/settings.json": "[]", "README.md": "x\n"})
    assert grammar.main([str(root)]) == 1
    assert "must hold a JSON object" in capsys.readouterr().err
