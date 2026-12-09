# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the Harper proxy in `tests/_guards/harper_proxy.py`.

The proxy's translations are tested message by message, and one session runs
it end to end in front of the fake `harper-ls` in `_guards.fake_harper`.
"""

import io
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, override

import pytest

from _guards import harper_proxy, lsp
from _guards.grammar import python_prose
from _guards.harper_proxy import Proxy, apply_changes, path_of, serve
from _guards.synthetic import write_tree
from fault.server import environment_with_paths, installs_the_guard

TESTS = Path(harper_proxy.__file__).resolve().parent.parent
"""The tests' directory, which holds `_guards`."""

_SETTINGS = """{
    "harper.path": ".vscode/harper-ls",
    "harper.dialect": "British",
    "harper.workspaceDictPath": ".harper-dictionary.txt",
    "harper.maxFileLength": 1000,
}
"""

_PYTHON = (
    'def f(name):\n    """Docs.\n\n    Args:\n        name: Is teh name.\n    """\n'
)


@pytest.fixture
def proxy(tmp_path: Path) -> Proxy:
    """A proxy for a repository whose settings name a dialect.

    Returns:
        The proxy, after the client's `initialize`.
    """
    root = write_tree(tmp_path / "repo", {".vscode/settings.json": _SETTINGS})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    proxy = Proxy(Path("/elsewhere"), scratch)
    initialize = {"id": 1, "method": "initialize", "params": {"rootUri": root.as_uri()}}
    assert proxy.from_client(initialize) == [("server", initialize)]
    assert proxy.root == root
    return proxy


def _open(proxy: Proxy, name: str, text: str, language: str = "python") -> lsp.Message:
    uri = (proxy.root / name).as_uri()
    document = {"uri": uri, "languageId": language, "version": 1, "text": text}
    message = {"method": "textDocument/didOpen", "params": {"textDocument": document}}
    [(peer, routed)] = proxy.from_client(message)
    assert peer == "server"
    return routed["params"]["textDocument"]


def _range(line: int, start: int, end: int) -> lsp.Message:
    return {
        "start": {"line": line, "character": start},
        "end": {"line": line, "character": end},
    }


def test_the_root_comes_from_the_workspace_folder_or_stays(tmp_path: Path) -> None:
    """A client that names no root URI may name a workspace folder instead."""
    proxy = Proxy(tmp_path, tmp_path)
    folder = {"workspaceFolders": [{"uri": "file:///repo", "name": "repo"}]}
    proxy.from_client({"id": 1, "method": "initialize", "params": folder})
    assert proxy.root == Path("/repo")
    proxy.from_client({"id": 2, "method": "initialize", "params": {}})
    assert proxy.root == Path("/repo")


def test_a_python_file_reaches_harper_as_its_markdown(proxy: Proxy) -> None:
    """Harper gets the prose of a Python file, as Markdown."""
    sent = _open(proxy, "pkg/a.py", _PYTHON)
    assert sent["languageId"] == "markdown"
    assert sent["text"] == python_prose(_PYTHON).text


def test_markdown_reaches_harper_as_it_is(proxy: Proxy) -> None:
    """A Markdown page other than an ADR is not rewritten."""
    sent = _open(proxy, "docs/a.md", "teh\n", "markdown")
    assert sent == {
        "uri": (proxy.root / "docs/a.md").as_uri(),
        "languageId": "markdown",
        "version": 1,
        "text": "teh\n",
    }


@pytest.mark.parametrize(
    ("name", "language"),
    [
        ("../outside.py", "python"),
        ("LICENSES/Apache-2.0.txt", "plaintext"),
        (".git/COMMIT_EDITMSG", "git-commit"),
        ("ignored/a.md", "markdown"),
    ],
)
def test_files_the_gate_never_checks_reach_harper_blank(
    proxy: Proxy, name: str, language: str
) -> None:
    """The editor shows no lint in a file that the gate would not check."""
    git = shutil.which("git")
    assert git is not None
    # git with fixed arguments, run on the test's own repository.
    subprocess.run(  # noqa: S603 - see the comment above
        [git, "-C", str(proxy.root), "init", "--quiet"], check=True, timeout=60
    )
    (proxy.root / ".gitignore").write_text("ignored/\n")
    sent = _open(proxy, name, "teh\nteh\n", language)
    assert sent["text"] == "\n\n"


def test_an_unsaved_buffer_reaches_harper_blank(proxy: Proxy) -> None:
    """A document with no file is not one that the gate checks."""
    document = {"uri": "untitled:Untitled-1", "languageId": "python", "version": 1}
    message = {
        "method": "textDocument/didOpen",
        "params": {"textDocument": {**document, "text": "# teh\n"}},
    }
    [(_, routed)] = proxy.from_client(message)
    assert routed["params"]["textDocument"]["text"] == "\n"


def test_harper_sees_no_prose_in_a_file_that_does_not_parse(proxy: Proxy) -> None:
    """While a Python file is broken, its prose is blank, with its line count."""
    assert _open(proxy, "a.py", '"""Unclosed.\n\nx = 1\n')["text"] == "\n\n\n"


def test_changes_are_rewritten_whole(proxy: Proxy) -> None:
    """Each change to a rewritten file sends Harper its whole new Markdown."""
    uri = _open(proxy, "a.py", "x = 1  # One.\n")["uri"]
    changes = [
        {"range": _range(0, 9, 12), "text": "Two"},
        {"range": _range(1, 0, 0), "text": "# Three.\n"},
    ]
    message = {
        "method": "textDocument/didChange",
        "params": {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": changes,
        },
    }
    [(_, routed)] = proxy.from_client(message)
    assert routed["params"]["contentChanges"] == [{"text": "Two.\nThree.\n"}]
    whole = {
        **message,
        "params": {**message["params"], "contentChanges": [{"text": "y = 2\n"}]},
    }
    [(_, routed)] = proxy.from_client(whole)
    assert routed["params"]["contentChanges"] == [{"text": "\n"}]


def test_a_change_to_a_file_read_as_it_is_passes_through(proxy: Proxy) -> None:
    """Only rewritten files are tracked."""
    uri = _open(proxy, "README.md", "teh\n", "markdown")["uri"]
    message = {
        "method": "textDocument/didChange",
        "params": {"textDocument": {"uri": uri}, "contentChanges": [{"text": "x"}]},
    }
    assert proxy.from_client(message) == [("server", message)]


def test_diagnostics_point_at_the_file(proxy: Proxy) -> None:
    """A lint in the Markdown is reported at the same text in the file."""
    uri = _open(proxy, "a.py", _PYTHON)["uri"]
    diagnostic = {"range": _range(4, 13, 16), "code": "SpellCheck", "message": "m"}
    message = {
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "diagnostics": [diagnostic]},
    }
    [(peer, routed)] = proxy.from_server(message)
    assert peer == "client"
    assert routed["params"]["diagnostics"] == [
        {**diagnostic, "range": _range(4, 17, 20)}
    ]
    assert _PYTHON.split("\n")[4][17:20] == "teh"


def test_diagnostics_of_a_closed_file_pass_through(proxy: Proxy) -> None:
    """After a file closes, its positions are no longer translated."""
    uri = _open(proxy, "a.py", _PYTHON)["uri"]
    close = {
        "method": "textDocument/didClose",
        "params": {"textDocument": {"uri": uri}},
    }
    assert proxy.from_client(close) == [("server", close)]
    message = {
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "diagnostics": [{"range": _range(4, 13, 16)}]},
    }
    assert proxy.from_server(message) == [("client", message)]


def test_harper_gets_the_shared_settings_in_its_own_shape(proxy: Proxy) -> None:
    """An item with no section gets every setting; one naming Harper's gets its own."""
    request = {
        "id": 7,
        "method": "workspace/configuration",
        "params": {"items": [{}, {"section": "harper-ls"}]},
    }
    [(peer, answer)] = proxy.from_server(request)
    assert peer == "server"
    whole, section = answer["result"]
    assert answer["id"] == 7
    assert whole == {"harper-ls": section}
    assert section["dialect"] == "British"
    assert section["workspaceDictPath"] == str(proxy.root / ".harper-dictionary.txt")


def test_a_client_s_own_settings_never_reach_harper(proxy: Proxy) -> None:
    """A settings change from the client is replaced by the shared settings."""
    own = {"harper-ls": {"dialect": "Australian", "userDictPath": "/home/me/words"}}
    message = {
        "method": "workspace/didChangeConfiguration",
        "params": {"settings": own},
    }
    [(peer, routed)] = proxy.from_client(message)
    assert peer == "server"
    assert routed["params"]["settings"]["harper-ls"]["dialect"] == "British"
    assert routed["params"]["settings"]["harper-ls"]["userDictPath"] != "/home/me/words"


def test_a_settings_error_is_shown_once_until_it_changes(proxy: Proxy) -> None:
    """Harper asks before each document; the client hears of each error once."""
    (proxy.root / ".vscode/settings.json").write_text("[]")
    request = {"id": 8, "method": "workspace/configuration", "params": {"items": [{}]}}
    assert len(proxy.from_server(request)) == 2
    assert len(proxy.from_server(request)) == 1
    (proxy.root / ".vscode/settings.json").write_text(_SETTINGS)
    assert len(proxy.from_server(request)) == 1
    (proxy.root / ".vscode/settings.json").write_text("[]")
    assert len(proxy.from_server(request)) == 2


def test_broken_settings_are_shown_and_harper_keeps_its_defaults(proxy: Proxy) -> None:
    """The client shows why the shared settings cannot be read."""
    (proxy.root / ".vscode/settings.json").write_text("[]")
    request = {"id": 8, "method": "workspace/configuration", "params": {"items": [{}]}}
    [(_, answer), (peer, shown)] = proxy.from_server(request)
    assert answer["result"] == [{"harper-ls": {}}]
    assert peer == "client"
    assert shown["method"] == "window/showMessage"
    assert "must hold a JSON object" in shown["params"]["message"]
    change = {"method": "workspace/didChangeConfiguration", "params": {"settings": {}}}
    [(_, routed)] = proxy.from_client(change)
    assert routed["params"]["settings"] == {"harper-ls": {}}


def test_code_actions_map_both_ways_and_hide_nothing(proxy: Proxy) -> None:
    """A fix edits the file at the lint, and no action hides a lint from the editor."""
    uri = _open(proxy, "a.py", _PYTHON)["uri"]
    request = {
        "id": 9,
        "method": "textDocument/codeAction",
        "params": {
            "textDocument": {"uri": uri},
            "range": _range(4, 17, 20),
            "context": {"diagnostics": [{"range": _range(4, 17, 20), "message": "m"}]},
        },
    }
    [(_, routed)] = proxy.from_client(request)
    assert routed["params"]["range"] == _range(4, 13, 16)
    assert routed["params"]["context"]["diagnostics"][0]["range"] == _range(4, 13, 16)
    fix = {"range": _range(4, 13, 16), "newText": "the"}
    document_change = {"textDocument": {"uri": uri, "version": 1}, "edits": [fix]}
    actions = [
        {"title": "Replace", "edit": {"changes": {uri: [fix]}}},
        {"title": "Replace too", "edit": {"documentChanges": [document_change]}},
        {
            "title": "Create",
            "edit": {"documentChanges": [{"kind": "create", "uri": uri}]},
        },
        {"title": "Add", "command": "HarperAddToWSDict", "arguments": ["teh", uri]},
        {"title": "Ignore", "command": {"title": "i", "command": "HarperIgnoreLint"}},
        {"title": "User", "command": "HarperAddToUserDict", "arguments": ["teh", uri]},
        {"title": "File", "command": "HarperAddToFileDict", "arguments": ["teh", uri]},
    ]
    [(peer, answer)] = proxy.from_server({"id": 9, "result": actions})
    assert peer == "client"
    assert [action["title"] for action in answer["result"]] == [
        "Replace",
        "Replace too",
        "Create",
        "Add",
    ]
    mapped = {**fix, "range": _range(4, 17, 20)}
    assert answer["result"][0]["edit"]["changes"][uri] == [mapped]
    assert answer["result"][1]["edit"]["documentChanges"][0]["edits"] == [mapped]
    assert proxy.from_server({"id": 9, "result": actions}) == [
        ("client", {"id": 9, "result": actions})
    ]


def test_an_empty_range_where_two_runs_meet_never_maps_backward(
    proxy: Proxy,
) -> None:
    """A cursor just after an entry's name asks for actions on an empty range."""
    uri = _open(proxy, "a.py", _PYTHON)["uri"]
    request = {
        "id": 13,
        "method": "textDocument/codeAction",
        "params": {"textDocument": {"uri": uri}, "range": _range(4, 12, 12)},
    }
    [(_, routed)] = proxy.from_client(request)
    assert routed["params"]["range"] == _range(4, 8, 8)


def test_a_code_action_error_and_other_files_pass_through(proxy: Proxy) -> None:
    """An error answer, and edits of files read as they are, are not changed."""
    uri = _open(proxy, "README.md", "teh\n", "markdown")["uri"]
    request = {
        "id": 10,
        "method": "textDocument/codeAction",
        "params": {"textDocument": {"uri": uri}, "range": _range(0, 0, 3)},
    }
    assert proxy.from_client(request) == [("server", request)]
    error = {"id": 10, "error": {"code": -1, "message": "no"}}
    assert proxy.from_server(error) == [("client", error)]
    edit = {"changes": {uri: [{"range": _range(0, 0, 3), "newText": "the"}]}}
    apply = {"id": 11, "method": "workspace/applyEdit", "params": {"edit": edit}}
    assert proxy.from_server(apply) == [("client", apply)]


def test_an_edit_that_harper_applies_points_at_the_file(proxy: Proxy) -> None:
    """A `workspace/applyEdit` request on a rewritten file is mapped too."""
    uri = _open(proxy, "a.py", _PYTHON)["uri"]
    edit = {"changes": {uri: [{"range": _range(4, 13, 16), "newText": "the"}]}}
    apply = {"id": 12, "method": "workspace/applyEdit", "params": {"edit": edit}}
    [(_, routed)] = proxy.from_server(apply)
    assert routed["params"]["edit"]["changes"][uri][0]["range"] == _range(4, 17, 20)


def test_changes_apply_in_utf16_columns() -> None:
    """A range counts UTF-16 units, and a line past the end clamps to the last."""
    text = "a\U0001d4b3b\nc"
    assert apply_changes(text, [{"range": _range(0, 3, 4), "text": "X"}]) == (
        "a\U0001d4b3X\nc"
    )
    assert apply_changes(text, [{"range": _range(9, 0, 0), "text": "Y"}]) == (
        "a\U0001d4b3b\nYc"
    )


def test_only_file_uris_name_local_paths() -> None:
    """Escapes are decoded, and another scheme has no path."""
    assert path_of("file:///a%20b/c.py") == Path("/a b/c.py")
    assert path_of("file:///repo/../outside.py") == Path("/outside.py")
    assert path_of("untitled:Untitled-1") is None


class _Client:
    # A client on pipes to `serve`, which runs in a thread of its own.

    def __init__(self, server: list[str], scratch: Path) -> None:
        to_read, self._to_write = os.pipe()
        self._from_read, from_write = os.pipe()
        self.status: list[int] = []
        self._client_in = os.fdopen(to_read, "rb")
        streams = (self._client_in, os.fdopen(from_write, "wb"))
        self._thread = threading.Thread(
            target=lambda: self.status.append(serve(server, *streams, scratch))
        )
        self._thread.start()
        self._writer = os.fdopen(self._to_write, "wb")
        self._inbox: queue.SimpleQueue[lsp.Message | None] = queue.SimpleQueue()
        self._reader = os.fdopen(self._from_read, "rb")
        self._reading = threading.Thread(target=lambda: self._read(self._reader))
        self._reading.start()

    def _read(self, stream: IO[bytes]) -> None:
        while (message := lsp.read_message(stream)) is not None:
            self._inbox.put(message)
        self._inbox.put(None)

    def send(self, message: lsp.Message) -> None:
        self._writer.write(lsp.encode(message))
        self._writer.flush()

    def until(self, wanted: Callable[[lsp.Message], bool]) -> lsp.Message:
        while True:
            message = self._inbox.get(timeout=30)
            assert message is not None
            if wanted(message):
                return message

    def finish(self) -> list[int]:
        self._writer.close()
        self._thread.join(timeout=60)
        self._reading.join(timeout=60)
        self._reader.close()
        self._client_in.close()
        return self.status


def _tests_first(monkeypatch: pytest.MonkeyPatch) -> None:
    # Put `tests/` before the session's path, which leads with the network
    # guard's `sitecustomize.py`, for the children that `serve` starts.
    monkeypatch.setenv("PYTHONPATH", str(TESTS), prepend=os.pathsep)


def test_a_session_s_harper_keeps_the_network_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `harper-ls` that a session starts keeps the session's path."""
    _tests_first(monkeypatch)
    assert installs_the_guard(os.environ)


def test_a_session_runs_through_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proxy relays a whole session, translating it, until Harper exits."""
    root = write_tree(tmp_path / "repo", {".vscode/settings.json": _SETTINGS})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(root)
    _tests_first(monkeypatch)
    client = _Client([sys.executable, "-m", "_guards.fake_harper"], scratch)
    client.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert client.until(lambda m: m.get("id") == 1)["result"]["capabilities"]
    uri = (root / "a.py").as_uri()
    document = {"uri": uri, "languageId": "python", "version": 1, "text": _PYTHON}
    opened = {"textDocument": document}
    client.send({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": opened})
    published = client.until(
        lambda m: m.get("method") == "textDocument/publishDiagnostics"
    )
    [diagnostic] = published["params"]["diagnostics"]
    assert diagnostic["range"] == _range(4, 17, 20)
    assert diagnostic["message"] == "teh in markdown (British)"
    client.send({"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": None})
    assert client.until(lambda m: m.get("id") == 2) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": None,
    }
    client.send({"jsonrpc": "2.0", "method": "exit", "params": None})
    assert client.finish() == [0]


class _Sink(io.BytesIO):
    # A client's stream that keeps what was written after the proxy closes it.
    @override
    def close(self) -> None:
        self.flush()


def test_a_harper_that_stops_reading_is_killed(tmp_path: Path) -> None:
    """When the client goes, a `harper-ls` that no longer reads does not linger."""
    stuck = [sys.executable, "-c", "import time; time.sleep(60)"]
    big = {"method": "custom/big", "params": {"text": "x" * 1_000_000}}
    client_in = io.BytesIO(lsp.encode(big))
    started = time.monotonic()
    status = serve(stuck, client_in, _Sink(), tmp_path, grace=0.5)
    assert status < 0
    assert time.monotonic() - started < 10


def _proxy_environment(launcher: Path, **extra: str) -> dict[str, str]:
    # The proxy's environment, with the fake `harper-ls` in `HARPER_LS`, and
    # `tests/` before the session's path.
    return {**environment_with_paths(TESTS), "HARPER_LS": str(launcher), **extra}


def test_the_proxy_keeps_the_network_guard(tmp_path: Path) -> None:
    """The proxy that the editor runs, and its `harper-ls`, keep the guard."""
    assert installs_the_guard(_proxy_environment(tmp_path / "harper-ls"))


def _started_proxy(tmp_path: Path, **extra: str) -> subprocess.Popen[bytes]:
    # The proxy as the editor runs it, with the fake `harper-ls` in `HARPER_LS`.
    root = write_tree(tmp_path / "repo", {".vscode/settings.json": _SETTINGS})
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "harper-ls"
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m _guards.fake_harper "$@"\n'
    )
    launcher.chmod(0o755)
    # This interpreter, running the proxy module.
    process = subprocess.Popen(
        [sys.executable, "-m", "_guards.harper_proxy"],
        cwd=root,
        env=_proxy_environment(launcher, **extra),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    process.stdin.write(lsp.encode(initialize))
    process.stdin.flush()
    assert lsp.read_message(process.stdout) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"capabilities": {"textDocumentSync": 1}},
    }
    return process


def _finish(process: subprocess.Popen[bytes]) -> tuple[int, str]:
    status = process.wait(timeout=60)
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    error = process.stderr.read().decode()
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close()
    return status, error


def test_the_proxy_exits_cleanly_while_its_input_stays_open(tmp_path: Path) -> None:
    """After `exit`, the proxy stops with Harper's status, even if its input is open."""
    process = _started_proxy(tmp_path)
    assert process.stdin is not None
    process.stdin.write(lsp.encode({"jsonrpc": "2.0", "method": "exit"}))
    process.stdin.flush()
    status, error = _finish(process)
    assert (status, "Fatal Python error" in error) == (0, False)


def test_the_proxy_stops_cleanly_on_sigterm(tmp_path: Path) -> None:
    """An editor that stops the proxy with `SIGTERM` gets the usual status."""
    process = _started_proxy(tmp_path)
    process.send_signal(signal.SIGTERM)
    status, error = _finish(process)
    assert (status, "Fatal Python error" in error) == (128 + signal.SIGTERM, False)


def test_the_proxy_warns_about_a_harper_ls_that_is_not_pinned(tmp_path: Path) -> None:
    """The editor's output shows that `HARPER_LS` runs another release."""
    process = _started_proxy(tmp_path, FAKE_HARPER_VERSION="9.9.9")
    assert process.stdin is not None
    process.stdin.write(lsp.encode({"jsonrpc": "2.0", "method": "exit"}))
    process.stdin.flush()
    status, error = _finish(process)
    assert status == 0
    assert "harper-proxy: warning: HARPER_LS names harper-ls 9.9.9" in error


def test_the_proxy_reports_a_harper_ls_it_cannot_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a `harper-ls` to run, the proxy says why and stops."""
    missing = tmp_path / "missing"
    monkeypatch.setenv("HARPER_LS", str(missing))
    assert harper_proxy.main([]) == 1
    assert f"harper-proxy: HARPER_LS names {missing}" in capsys.readouterr().err


def test_the_proxy_reports_a_server_it_cannot_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that is not a program, such as an empty file, fails with a message."""
    empty = tmp_path / "harper-ls"
    empty.write_bytes(b"")
    empty.chmod(0o755)
    # `main` sets the handlers that an editor's signals reach; put pytest's back.
    saved = {stop: signal.getsignal(stop) for stop in (signal.SIGTERM, signal.SIGHUP)}
    try:
        assert harper_proxy.main([str(empty), "--stdio"]) == 1
    finally:
        for stop, handler in saved.items():
            signal.signal(stop, handler)
    assert f"harper-proxy: cannot start {empty}: " in capsys.readouterr().err
