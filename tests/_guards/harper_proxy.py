# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The Harper language server that the editor and the grammar gate both run.

`harper-ls`, Harper's language server, reads the comments and docstrings of a
Python file and the values of a TOML file as plain text, and it checks the
References of each ADR. This proxy stands between a client (the editor or the
gate) and `harper-ls`, at the release that `tests/_guards/harper.toml` pins
(see `_guards.harper_release`). It hands `harper-ls` the Markdown that
`_guards.grammar` writes in place of such a file. It maps each position in
Harper's answers back to the file's own line and column, and each position in
the client's requests forward, so the client never sees the Markdown. While a
Python file does not parse, Harper sees no prose in it.

Harper also sees no prose in a document that the gate never checks: a file
outside the repository or one that git ignores, a file that is not Markdown,
Python, or TOML, an unsaved buffer, or a commit message. So the editor shows
the lints of the gate and no others.

The proxy answers Harper's requests for its settings itself, with the
settings in `.vscode/settings.json`, never a contributor's own. It also drops
the code actions that would hide a lint from the editor but not from the
gate: ignoring a lint, and adding a word to the user or the file dictionary.
A word that belongs in the dictionary goes in the workspace dictionary, which
the gate reads too.

`pixi run harper-server` runs the proxy, and `.vscode/harper-ls` runs that
for the editor. The proxy speaks the protocol on its standard input and
output. Its arguments, if any, are the command line that starts `harper-ls`,
as the gate gives it. Without them, it runs the pinned `harper-ls`, or the
one that `HARPER_LS` names. In that case, it writes a warning on its standard
error when the server is not the pinned release.
"""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tokenize
import urllib.parse
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import IO, Any, Literal

from _guards import harper_release, lsp
from _guards.grammar import (
    LANGUAGES,
    SETTINGS,
    GrammarError,
    Prose,
    parse_settings,
    rewrite,
)

type Peer = Literal["client", "server"]
"""Where a message goes: to the client, or to `harper-ls`."""

type Route = tuple[Peer, lsp.Message]
"""A message and where it goes."""

SECTION = "harper-ls"
"""The section of the settings that `harper-ls` reads."""

HIDING = frozenset({"HarperIgnoreLint", "HarperAddToUserDict", "HarperAddToFileDict"})
"""The commands of the code actions that would hide a lint only in the editor."""

_ERROR = 1


def path_of(uri: str) -> Path | None:
    """Return the local path that a `file:` URI names.

    Args:
        uri: A URI.

    Returns:
        The path, without `..` steps, or `None` for any other scheme.
    """
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme != "file":
        return None
    return Path(os.path.normpath(urllib.parse.unquote(parsed.path)))


def apply_changes(text: str, changes: list[lsp.Message]) -> str:
    """Apply a client's content changes to a document's text.

    Args:
        text: The text before the changes.
        changes: The changes, each the whole new text or a range to replace.

    Returns:
        The text after the changes.
    """
    for change in changes:
        new = str(change["text"])
        if "range" not in change:
            text = new
            continue
        start = _offset(text, change["range"]["start"])
        end = _offset(text, change["range"]["end"])
        text = text[:start] + new + text[end:]
    return text


def _offset(text: str, position: lsp.Message) -> int:
    lines = text.split("\n")
    number = min(position["line"], len(lines) - 1)
    before = sum(len(line) + 1 for line in lines[:number])
    return before + lsp.index(lines[number], position["character"])


def _map_range(value: lsp.Message, to: Callable[..., int]) -> lsp.Message:
    # Map both ends of a range, each kept on its own line. An empty range where
    # two runs meet would map backward, which makes `harper-ls` panic, so an
    # end never comes before its start.
    start, end = value["start"], value["end"]
    first = to(start["line"], start["character"])
    last = to(end["line"], end["character"], end=True)
    if end["line"] == start["line"]:
        last = max(last, first)
    return {
        "start": {"line": start["line"], "character": first},
        "end": {"line": end["line"], "character": last},
    }


def blank(text: str) -> Prose:
    """Return Markdown with no prose, with as many lines as a text.

    Args:
        text: The text.

    Returns:
        Empty lines, one for each line of the text.
    """
    count = text.count("\n") + 1
    return Prose("\n" * (count - 1), ((),) * count)


def ignored(root: Path, path: Path) -> bool:
    """Tell whether git ignores a file, so the gate never checks it.

    Args:
        root: The repository root.
        path: The file.

    Returns:
        Whether `git check-ignore` matches the file; `False` if git cannot
        tell.
    """
    git = shutil.which("git")
    if git is None:
        return False
    try:
        # git with fixed arguments and a path that the client named.
        result = subprocess.run(  # noqa: S603 - see the comment above
            [git, "-C", str(root), "check-ignore", "--quiet", "--", str(path)],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


class Proxy:
    """Translates the messages between a client and `harper-ls`.

    Every method returns the messages to send, each with where it goes.
    """

    def __init__(self, root: Path, scratch: Path) -> None:
        """Start with no open documents.

        Args:
            root: The repository root, until the client names its own.
            scratch: An empty directory for the dictionaries that stay empty.
        """
        self.root = root
        self._scratch = scratch
        self._sources: dict[str, str] = {}
        self._prose: dict[str, Prose] = {}
        self._checked: dict[str, PurePosixPath | None] = {}
        self._actions: set[int | str] = set()
        self._shown: str | None = None

    def config(self) -> tuple[dict[str, Any], str | None]:
        """Read the settings that `harper-ls` gets.

        Returns:
            The settings, and `None`; or Harper's defaults and the reason the
            shared settings cannot be read, for the client to show.
        """
        try:
            text = (self.root / SETTINGS).read_text(encoding="utf-8")
            return parse_settings(text).config(self.root, self._scratch), None
        except (GrammarError, OSError) as error:
            return {}, f"grammar: {error}"

    def _checked_path(self, uri: str) -> PurePosixPath | None:
        # The path, relative to the root, of a document that the gate would
        # check, or `None`.
        path = path_of(uri)
        if path is None or not path.is_relative_to(self.root):
            return None
        relative = PurePosixPath(path.relative_to(self.root).as_posix())
        if relative.suffix not in LANGUAGES or ignored(self.root, path):
            return None
        return relative

    def _rewrite(self, uri: str, text: str) -> Prose | None:
        if uri not in self._checked:
            self._checked[uri] = self._checked_path(uri)
        relative = self._checked[uri]
        if relative is None:
            prose = blank(text)
        else:
            try:
                prose = rewrite(relative, text)
            except (
                SyntaxError,
                ValueError,
                RecursionError,
                MemoryError,
                tokenize.TokenError,
            ):
                prose = blank(text)
        if prose is not None:
            self._sources[uri] = text
            self._prose[uri] = prose
        return prose

    def from_client(self, message: lsp.Message) -> list[Route]:
        """Translate a message from the client.

        Args:
            message: The client's message.

        Returns:
            The messages to send.
        """
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            folders = params.get("workspaceFolders") or []
            uri = params.get("rootUri") or (folders[0]["uri"] if folders else "")
            self.root = path_of(uri) or self.root
        elif method == "workspace/didChangeConfiguration":
            config, error = self.config()
            changed = _with(message, settings={SECTION: config})
            return [("server", changed), *self._show(error)]
        elif method == "textDocument/didOpen":
            document = params["textDocument"]
            prose = self._rewrite(document["uri"], document["text"])
            if prose is not None:
                changed = {**document, "languageId": "markdown", "text": prose.text}
                message = _with(message, textDocument=changed)
        elif method == "textDocument/didChange":
            uri = params["textDocument"]["uri"]
            if uri in self._sources:
                text = apply_changes(self._sources[uri], params["contentChanges"])
                prose = self._rewrite(uri, text)
                assert prose is not None
                message = _with(message, contentChanges=[{"text": prose.text}])
        elif method == "textDocument/didClose":
            uri = params["textDocument"]["uri"]
            self._sources.pop(uri, None)
            self._prose.pop(uri, None)
            self._checked.pop(uri, None)
        elif method == "textDocument/codeAction":
            self._actions.add(message["id"])
            prose = self._prose.get(params["textDocument"]["uri"])
            if prose is not None:
                to = prose.to_prose
                context = params.get("context") or {}
                diagnostics = [
                    {**d, "range": _map_range(d["range"], to)}
                    for d in context.get("diagnostics", [])
                ]
                message = _with(
                    message,
                    range=_map_range(params["range"], to),
                    context={**context, "diagnostics": diagnostics},
                )
        return [("server", message)]

    def from_server(self, message: lsp.Message) -> list[Route]:
        """Translate a message from `harper-ls`.

        Args:
            message: The server's message.

        Returns:
            The messages to send.
        """
        method = message.get("method")
        params = message.get("params") or {}
        if method == "workspace/configuration":
            config, error = self.config()
            # An item that names no section asks for every setting, of which
            # Harper reads its own section.
            result = [
                config if item.get("section") == SECTION else {SECTION: config}
                for item in params.get("items", [])
            ]
            answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            return [("server", answer), *self._show(error)]
        if method == "textDocument/publishDiagnostics":
            prose = self._prose.get(params["uri"])
            if prose is not None:
                to = prose.to_source
                diagnostics = [
                    {**d, "range": _map_range(d["range"], to)}
                    for d in params["diagnostics"]
                ]
                message = _with(message, diagnostics=diagnostics)
        elif method == "workspace/applyEdit":
            message = _with(message, edit=self._map_edit(params["edit"]))
        elif method is None and message.get("id") in self._actions:
            self._actions.discard(message["id"])
            if isinstance(message.get("result"), list):
                actions = [
                    self._map_action(action)
                    for action in message["result"]
                    if _command(action) not in HIDING
                ]
                message = {**message, "result": actions}
        return [("client", message)]

    def _show(self, error: str | None) -> list[Route]:
        # Show each new error once, not at every request for the settings.
        shown, self._shown = self._shown, error
        if error is None or error == shown:
            return []
        params = {"type": _ERROR, "message": error}
        message = {"jsonrpc": "2.0", "method": "window/showMessage", "params": params}
        return [("client", message)]

    def _map_action(self, action: lsp.Message) -> lsp.Message:
        if "edit" in action:
            action = {**action, "edit": self._map_edit(action["edit"])}
        return action

    def _map_edit(self, edit: lsp.Message) -> lsp.Message:
        edit = dict(edit)
        if "changes" in edit:
            edit["changes"] = {
                uri: self._map_edits(uri, edits)
                for uri, edits in edit["changes"].items()
            }
        if "documentChanges" in edit:
            edit["documentChanges"] = [
                {
                    **change,
                    "edits": self._map_edits(
                        change["textDocument"]["uri"], change["edits"]
                    ),
                }
                if "edits" in change
                else change
                for change in edit["documentChanges"]
            ]
        return edit

    def _map_edits(self, uri: str, edits: list[lsp.Message]) -> list[lsp.Message]:
        prose = self._prose.get(uri)
        if prose is None:
            return edits
        to = prose.to_source
        return [{**edit, "range": _map_range(edit["range"], to)} for edit in edits]


def _with(message: lsp.Message, **params: object) -> lsp.Message:
    return {**message, "params": {**(message.get("params") or {}), **params}}


def _command(action: lsp.Message) -> str | None:
    # The command a code action runs: a bare command, or one inside an action.
    command = action.get("command")
    if isinstance(command, dict):
        command = command.get("command")
    return command if isinstance(command, str) else None


def serve(
    server: list[str],
    client_in: IO[bytes],
    client_out: IO[bytes],
    scratch: Path,
    grace: float = 5.0,
) -> int:
    """Run `harper-ls` behind the proxy until the client or the server stops.

    Args:
        server: The command line that starts `harper-ls`.
        client_in: The stream the client writes to.
        client_out: The stream the client reads from.
        scratch: An empty directory for the dictionaries that stay empty.
        grace: The seconds that `harper-ls` gets to stop, and the proxy to
            finish writing, before they are cut off.

    Returns:
        The exit status of `harper-ls`, negative if it had to be killed.

    Raises:
        HarperError: If `harper-ls` cannot be started.
    """
    # The pinned `harper-ls`, the one in `HARPER_LS`, or the gate's or a test's.
    try:
        process = subprocess.Popen(  # noqa: S603 - see the comment above
            server, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
    except OSError as error:
        msg = f"cannot start {server[0]}: {error}"
        raise harper_release.HarperError(msg) from error
    assert process.stdin is not None
    assert process.stdout is not None
    proxy = Proxy(Path.cwd(), scratch)
    outboxes = {"server": lsp.Outbox(process.stdin), "client": lsp.Outbox(client_out)}
    lock = threading.Lock()
    done = threading.Event()

    def pump(
        stream: IO[bytes], translate: Callable[[lsp.Message], list[Route]]
    ) -> None:
        try:
            while (message := lsp.read_message(stream)) is not None:
                with lock:
                    routes = translate(message)
                for peer, routed in routes:
                    outboxes[peer].send(routed)
        finally:
            done.set()

    from_server = threading.Thread(
        target=pump, args=(process.stdout, proxy.from_server), daemon=True
    )
    from_server.start()
    threading.Thread(
        target=pump, args=(client_in, proxy.from_client), daemon=True
    ).start()
    try:
        done.wait()
    finally:
        # A `harper-ls` that has stopped reading is killed, never left behind.
        outboxes["server"].close(timeout=grace)
        try:
            status = process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            process.kill()
            status = process.wait()
        # Relay what Harper wrote before it stopped, then let the client go.
        from_server.join(timeout=grace)
        process.stdout.close()
        outboxes["client"].close(timeout=grace)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    """Run the proxy on standard input and output.

    Args:
        argv: The command line that starts `harper-ls`; by default, this
            process's arguments. Without one, the proxy runs the pinned
            `harper-ls`, or the one that `HARPER_LS` names.

    Returns:
        The exit status: 1 if `harper-ls` cannot be had, `128 + n` if the
        proxy or `harper-ls` stopped on signal `n`, or else the status of
        `harper-ls`.
    """
    server = list(sys.argv[1:] if argv is None else argv)
    if not server:
        try:
            found = harper_release.resolve()
        except harper_release.HarperError as error:
            sys.stderr.write(f"harper-proxy: {error}\n")
            return 1
        if found.warning is not None:
            sys.stderr.write(f"harper-proxy: warning: {found.warning}\n")
        server = [found.executable, "--stdio"]
    for stop in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(stop, lambda number, _: sys.exit(128 + number))
    try:
        with tempfile.TemporaryDirectory() as scratch:
            status = serve(server, sys.stdin.buffer, sys.stdout.buffer, Path(scratch))
    except harper_release.HarperError as error:
        sys.stderr.write(f"harper-proxy: {error}\n")
        return 1
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 1
    return 128 - status if status < 0 else status


if __name__ == "__main__":
    code = main()
    sys.stderr.flush()
    # A thread may still be reading the client's input, whose lock would
    # abort an ordinary exit.
    os._exit(code)
