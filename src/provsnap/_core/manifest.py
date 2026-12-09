# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The retrieval manifest: its rows, their canonical form, and its strict reader.

A run lists every blob that it read in its retrieval manifest, so that
`verify` and `gc` find each one: the pinned and the observed artifacts that
its plans request, and the reads that planning makes, which `resolve` and
`plan` send. The lock's `context.retrieval_manifest` names the file and
records its row count and its SHA-256 ("`context`" in the lock
specification); no ID covers it.

The file is JSON Lines in UTF-8: one object per line, each in canonical JSON
("Canonical JSON" in the lock specification) and ended by a linefeed. The
lines are sorted by `raw_sha256`, then by `url`, and then by their own bytes,
so that one set of rows gives one file. Each row has ten members:

- `source`: the source ID of the adapter that read the blob;
- `kind`: `pinned`, `observed`, or `planning`;
- `url`: the URL in redacted form, as the journal shows it: printable ASCII
  with no space;
- `raw_sha256` and `content_sha256`: the blob's two digests;
- `size`: the blob's size in bytes;
- `content_encoding`: `identity` or `gzip`, as served;
- `artifact`: the filename of a pinned artifact, and null for any other row;
- `started_at` and `finished_at`: when the read began and ended, as timestamp
  strings. A clock can step back, so they are not compared.

`read_manifest` reads a manifest strictly and repairs nothing. Each line is
JSON as a lock's text is read, with no repeated key, no fraction, and no
number outside 0 to 2^53 - 1, and it equals its canonical form byte for byte.
The bytes are stored ones, which only provsnap wrote, so a manifest that
breaks a rule is a damaged one: an `IntegrityError`. Its message names the
line, and a member only by one of the ten names above, never by a key or a
value that the line holds. A caller narrows it to its own condition, as
`verify`, `gc`, and the rebuild of the catalog each do.
"""

import re
from collections.abc import Iterable
from enum import StrEnum
from functools import partial
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, ValidationError, model_validator

from provsnap._core.adapters import ContentEncoding, Retrieved
from provsnap._core.canonical import canonical_json, digest, misuse
from provsnap._core.errors import IntegrityError, InternalError, ProvsnapError
from provsnap._core.lock import RetrievalManifest
from provsnap._core.model import (
    FILE_NAME_PATTERN,
    NOT_FILE_NAMES,
    Count,
    Digest,
    FileName,
    Model,
    SourceId,
    Timestamp,
    rule_error,
    validation_message,
)
from provsnap._core.reader import parse_lock_text

__all__ = [
    "ManifestKind",
    "ManifestRow",
    "manifest_bytes",
    "manifest_row",
    "read_manifest",
]

_SHOWN_URL_PATTERN = r"^[\x21-\x7e]+$"
_FILE_NAME = re.compile(FILE_NAME_PATTERN, re.ASCII)


class ManifestKind(StrEnum):
    """What a blob of the retrieval manifest is to the run that read it."""

    PINNED = "pinned"
    """A planned request's response that is a pinned artifact."""

    OBSERVED = "observed"
    """A planned request's response that is an observed artifact."""

    PLANNING = "planning"
    """A read that `resolve` or `plan` made."""


def _member(kind: type[StrEnum], value: object) -> object:
    # A row is read from parsed JSON, where a kind or an encoding is a string.
    # Strict validation takes only a member, so a string that is the value of
    # one becomes that member, and anything else is left for strict
    # validation to refuse, with a message that does not echo it.
    if type(value) is str and value in kind.__members__.values():
        return kind(value)
    return value


class ManifestRow(Model):
    """One row of a retrieval manifest: one blob that the run read.

    Attributes:
        source: The source ID of the adapter that read the blob.
        kind: Whether it is a pinned or an observed artifact, or a read that
            planning made.
        url: The URL in redacted form.
        raw_sha256: The digest of the blob's bytes as served.
        content_sha256: The digest of its content.
        size: Its size in bytes.
        content_encoding: The content encoding that it was served with.
        artifact: The filename of a pinned artifact, or `None` for any other
            kind.
        started_at: When the read began.
        finished_at: When it ended.
    """

    source: SourceId
    kind: Annotated[ManifestKind, BeforeValidator(partial(_member, ManifestKind))]
    url: Annotated[str, Field(pattern=_SHOWN_URL_PATTERN)]
    raw_sha256: Digest
    content_sha256: Digest
    size: Count
    content_encoding: Annotated[
        ContentEncoding, BeforeValidator(partial(_member, ContentEncoding))
    ]
    artifact: FileName | None
    started_at: Timestamp
    finished_at: Timestamp

    @model_validator(mode="after")
    def _an_artifact_exactly_when_pinned(self) -> Self:
        if (self.kind is ManifestKind.PINNED) != (self.artifact is not None):
            msg = "a row names an artifact exactly when its kind is pinned"
            raise rule_error(msg)
        if self.artifact is not None and (
            _FILE_NAME.fullmatch(self.artifact) is None
            or self.artifact in NOT_FILE_NAMES
        ):
            msg = (
                "an artifact's name is a filename: 1 to 255 printable ASCII"
                " characters with no space, /, or backslash, and neither . nor .."
            )
            raise rule_error(msg)
        return self

    def line(self) -> bytes:
        """Return the row's line, without its linefeed.

        Returns:
            The canonical JSON of the row.
        """
        return canonical_json(self.model_dump(mode="json"))


def manifest_row(
    source: str,
    retrieved: Retrieved,
    *,
    planning: bool,
    started_at: str,
    finished_at: str,
) -> ManifestRow:
    """Build the row of one blob that a run read.

    Args:
        source: The source ID of the adapter that read it.
        retrieved: What the adapter's context returned for the read.
        planning: Whether `resolve` or `plan` made the read, which makes it a
            planning read whatever it requested.
        started_at: When the read began, as a timestamp string.
        finished_at: When it ended, as a timestamp string.

    Returns:
        The row: a planning read; otherwise a pinned artifact when its
        planned request names one, and an observed artifact when not.

    Raises:
        InternalError: If a value breaks a rule of a row.
    """
    artifact = None
    kind = ManifestKind.PLANNING
    if not planning:
        request = retrieved.request
        artifact = None if request is None else request.artifact
        kind = ManifestKind.OBSERVED if artifact is None else ManifestKind.PINNED
    try:
        return ManifestRow(
            source=source,
            kind=kind,
            url=retrieved.shown_url,
            raw_sha256=retrieved.raw_sha256,
            content_sha256=retrieved.content_sha256,
            size=retrieved.size,
            content_encoding=retrieved.content_encoding,
            artifact=artifact,
            started_at=started_at,
            finished_at=finished_at,
        )
    except ValidationError as error:
        problem = validation_message(error, "row", inside=True)
        msg = f"a retrieval manifest's {problem}"
        raise InternalError(msg) from None


def manifest_bytes(rows: Iterable[ManifestRow]) -> bytes:
    """Write the retrieval manifest of a run.

    Args:
        rows: Every row, in any order. Two equal rows are both kept.

    Returns:
        The file's bytes: each row's canonical line and a linefeed, sorted
        by `raw_sha256`, then by `url`, then by the line's bytes. Empty when
        there is no row.
    """
    lines = sorted((row.raw_sha256, row.url, row.line()) for row in rows)
    return b"".join(line + b"\n" for _, _, line in lines)


def read_manifest(
    data: bytes, expected: RetrievalManifest | None = None
) -> tuple[ManifestRow, ...]:
    """Read a retrieval manifest strictly.

    Args:
        data: The bytes of the file.
        expected: What the lock's `context.retrieval_manifest` records, whose
            SHA-256 and row count the file must have; `None` to read the file
            alone.

    Returns:
        The rows, in the file's order.

    Raises:
        IntegrityError: If the file's SHA-256 or its row count is not the
            lock's, or its last line has no linefeed. Or if a line is not JSON
            as a lock's text is read, is not in canonical form, breaks a rule
            of a row, or is out of order.
        InternalError: If `data` is not `bytes`.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    if expected is not None and digest(data) != expected.sha256:
        msg = "the retrieval manifest's SHA-256 is not the one that its lock records"
        raise IntegrityError(msg)
    if data and not data.endswith(b"\n"):
        msg = "the retrieval manifest's last line does not end with a linefeed"
        raise IntegrityError(msg)
    lines = data.split(b"\n")[:-1]
    if expected is not None and len(lines) != expected.rows:
        msg = (
            f"the retrieval manifest has {len(lines)} rows, and its lock records"
            f" {expected.rows}"
        )
        raise IntegrityError(msg)
    rows: list[ManifestRow] = []
    previous: tuple[str, str, bytes] | None = None
    for number, line in enumerate(lines, start=1):
        row = _row(line, f"line {number} of the retrieval manifest")
        key = (row.raw_sha256, row.url, line)
        if previous is not None and key < previous:
            msg = (
                f"line {number} of the retrieval manifest is out of order: rows are"
                " sorted by raw_sha256, then by url, then by their bytes"
            )
            raise IntegrityError(msg)
        previous = key
        rows.append(row)
    return tuple(rows)


def _row(line: bytes, where: str) -> ManifestRow:
    # A message names the condition that the line meets and never its text.
    try:
        value = parse_lock_text(line)
    except ProvsnapError as error:
        msg = f"{where} is not JSON as a lock's text is read: {error.code}"
        raise IntegrityError(msg) from None
    if canonical_json(value) != line:
        msg = f"{where} is not in canonical form"
        raise IntegrityError(msg)
    try:
        return ManifestRow.model_validate(value)
    except ValidationError as error:
        msg = f"{where} breaks a rule of a row: {_problem(error)}"
        raise IntegrityError(msg) from None


def _problem(error: ValidationError) -> str:
    # What is wrong with a row. The location of a member that a row does not
    # have is its key, which is the line's, so it is left out; any other
    # location is one of a row's own members. A check's message that quotes
    # the string it refuses after the location loses the string.
    failures = error.errors()
    first = failures[0]
    if first["type"] != "extra_forbidden":
        problem = validation_message(error, "row", inside=True)
        refused = first["input"]
        if type(refused) is str:
            problem = problem.replace(f": {refused} ", ": ")
        return problem
    problem = "row: a member is not one of the ten of a row"
    if len(failures) > 1:
        problem += f" (and {len(failures) - 1} more)"
    return problem
