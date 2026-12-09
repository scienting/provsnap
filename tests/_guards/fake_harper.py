# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A stand-in for `harper-ls`, for the self-tests of the grammar gate and proxy.

Harper itself is downloaded when the gate or the editor first runs it, so the
self-tests run the real proxy in front of this fake. It speaks the Language
Server Protocol on its standard input and output, as `harper-ls` does. When a
document opens, it asks for its settings with an item that names no section, as
`harper-ls` does. It then reports each `teh` in the text it was given as a
`SpellCheck` lint, whose message names the document's language and the dialect
from the settings. A code action offers a replacement and the commands of
`harper-ls`. A document named `silent.md` makes the fake stop reading, as a
stuck `harper-ls` does, and one named `error.md` gets an error message. If
`FAKE_HARPER_PIDS` names a file, the fake appends its process ID to it. With
`--version`, it reports the pinned version of `harper-ls`, or the one in
`FAKE_HARPER_VERSION`, and exits.
"""

import os
import re
import sys
import time
from pathlib import Path
from typing import IO

from _guards import harper_release, lsp

_TYPO = re.compile(r"\bteh\b")
_CONFIGURATION = "fake-configuration"


def diagnostics(text: str, language: str, dialect: str) -> list[lsp.Message]:
    """Report each `teh` in a text.

    Args:
        text: The text that the fake was given.
        language: The language identifier it was given with.
        dialect: The dialect from its settings.

    Returns:
        One diagnostic for each `teh`, in the protocol's positions.
    """
    found = []
    for number, line in enumerate(text.split("\n")):
        for match in _TYPO.finditer(line):
            start = lsp.width(line[: match.start()])
            found.append(
                {
                    "range": {
                        "start": {"line": number, "character": start},
                        "end": {"line": number, "character": start + 3},
                    },
                    "code": "SpellCheck",
                    "message": f"teh in {language} ({dialect})",
                }
            )
    return found


def actions(uri: str, diagnostic_range: lsp.Message) -> list[lsp.Message]:
    """Offer the code actions that `harper-ls` offers for a misspelling.

    Args:
        uri: The document.
        diagnostic_range: The range that the client asked about.

    Returns:
        A replacement, and the commands to ignore the lint and to add the
        word to each dictionary.
    """
    edit = {"changes": {uri: [{"range": diagnostic_range, "newText": "the"}]}}
    commands = [
        "HarperIgnoreLint",
        "HarperAddToUserDict",
        "HarperAddToWSDict",
        "HarperAddToFileDict",
    ]
    return [
        {"title": "Replace with: “the”", "kind": "quickfix", "edit": edit},
        *({"title": name, "command": name, "arguments": [uri]} for name in commands),
    ]


class _Fake:
    # The fake's state: the documents that wait for their settings.

    def __init__(self, stdout: IO[bytes]) -> None:
        self.stdout = stdout
        self.opened: list[lsp.Message] = []

    def send(self, message: lsp.Message) -> None:
        self.stdout.write(lsp.encode({"jsonrpc": "2.0", **message}))
        self.stdout.flush()

    def answer(self, message: lsp.Message, result: object) -> None:
        self.send({"id": message["id"], "result": result})

    def open(self, document: lsp.Message) -> None:
        if document["uri"].endswith("/silent.md"):
            time.sleep(3600)
            return
        if document["uri"].endswith("/error.md"):
            shown = {"type": 1, "message": "the fake failed"}
            self.send({"method": "window/showMessage", "params": shown})
            return
        self.opened.append(document)
        request = {"items": [{}]}
        self.send(
            {
                "id": _CONFIGURATION,
                "method": "workspace/configuration",
                "params": request,
            }
        )

    def publish(self, settings: object) -> None:
        document = self.opened.pop(0)
        section = settings[0] if isinstance(settings, list) and settings else None
        harper = section.get("harper-ls", {}) if isinstance(section, dict) else {}
        found = diagnostics(
            document["text"], document["languageId"], harper.get("dialect", "none")
        )
        published = {"uri": document["uri"], "diagnostics": found}
        self.send({"method": "textDocument/publishDiagnostics", "params": published})


def serve(stdin: IO[bytes], stdout: IO[bytes]) -> int:
    """Answer the protocol until `exit` or the end of input.

    Args:
        stdin: The stream the client writes to.
        stdout: The stream the client reads from.

    Returns:
        The exit status, 0.
    """
    fake = _Fake(stdout)
    while (message := lsp.read_message(stdin)) is not None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "exit":
            break
        if method == "initialize":
            fake.answer(message, {"capabilities": {"textDocumentSync": 1}})
        elif method == "textDocument/didOpen":
            fake.open(params["textDocument"])
        elif message.get("id") == _CONFIGURATION and fake.opened:
            fake.publish(message.get("result"))
        elif method == "textDocument/codeAction":
            fake.answer(
                message, actions(params["textDocument"]["uri"], params["range"])
            )
        elif "id" in message and method is not None:
            fake.answer(message, None)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        version = os.environ.get("FAKE_HARPER_VERSION")
        version = version or harper_release.read_pin().version
        sys.stdout.write(f"harper-ls {version}\n")
        sys.exit(0)
    if (pids := os.environ.get("FAKE_HARPER_PIDS")) is not None:
        with Path(pids).open("a", encoding="utf-8") as record:
            record.write(f"{os.getpid()}\n")
    sys.exit(serve(sys.stdin.buffer, sys.stdout.buffer))
