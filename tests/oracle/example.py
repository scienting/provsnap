# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The known-answer vectors, read once, and the inputs behind the example lock.

The example lock of "Example Locks (Informative)" in the lock specification
(`docs/spec/lock-v1.md`), vector `lock-snapshot-id`, names in `computed_from`
the vectors that hold its schemas, records, release file, and described files.
Both test modules build their inputs from here.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oracle.lockv1 import licensing_id, load_carrier, snapshot_id

VECTORS_FILE = (
    Path(__file__).resolve().parents[2] / "docs" / "spec" / "lock-v1-vectors.json"
)
"""The known-answer vectors of lock version 1."""

_TEXT = VECTORS_FILE.read_text(encoding="utf-8")
FILE: dict[str, Any] = json.loads(_TEXT)
"""The vector file, as plain JSON."""

VECTORS: dict[str, dict[str, Any]] = {v["id"]: v for v in FILE["vectors"]}
"""Each vector by ID, as plain JSON."""

_CARRIER_FILE: Any = load_carrier(_TEXT)
CARRIER: dict[str, dict[str, Any]] = {v["id"]: v for v in _CARRIER_FILE["vectors"]}
"""The same vectors with number tokens as text, as the record carrier reads them."""

EXAMPLE = VECTORS["lock-snapshot-id"]
"""The example lock's vector."""


@dataclass(frozen=True, slots=True)
class RecordSetSource:
    """The vectors behind one record set of a lock, from its `computed_from`.

    Attributes:
        name: The record set's name.
        schema_vector: The vector that holds its schema description.
        records_vector: The vector that holds its records and its data root.
        license_vector: The vector that holds its license root.
        count_vectors: Any vectors that hold its window counts.
    """

    name: str
    schema_vector: str
    records_vector: str
    license_vector: str
    count_vectors: tuple[str, ...]

    @property
    def schema(self) -> object:
        """The schema description."""
        return VECTORS[self.schema_vector]["input"]["schema"]

    @property
    def records(self) -> list[Any]:
        """The records as plain JSON, as a writer of the carrier gives them."""
        return VECTORS[self.records_vector]["input"]["records"]

    @property
    def carrier_records(self) -> list[Any]:
        """The records with number tokens as text, as the carrier reads them."""
        return CARRIER[self.records_vector]["input"]["records"]

    @property
    def described(self) -> dict[str, bytes]:
        """The files that the records describe, by entry."""
        files = VECTORS[self.records_vector]["input"].get("file_bytes_hex", {})
        return {entry: bytes.fromhex(hex_bytes) for entry, hex_bytes in files.items()}


def record_set_sources(computed_from: dict[str, Any]) -> dict[str, RecordSetSource]:
    """Read the record-set entries of a lock vector's `computed_from`.

    Args:
        computed_from: The member, whose record-set entries are lists.

    Returns:
        Each record set's sources, by name.
    """
    return {
        name: RecordSetSource(name, ids[0], ids[1], ids[2], tuple(ids[3:]))
        for name, ids in computed_from.items()
        if isinstance(ids, list)
    }


def release_file(computed_from: dict[str, Any]) -> bytes:
    """Give the bytes of the pinned artifact that `computed_from` names.

    Args:
        computed_from: The member, whose `artifact` entry names a vector.

    Returns:
        The artifact's bytes as served.
    """
    return bytes.fromhex(VECTORS[computed_from["artifact"]]["input"]["raw_bytes_hex"])


def with_ids(lock: dict[str, Any]) -> dict[str, Any]:
    """Recompute both IDs of a lock after a change.

    Args:
        lock: The lock, changed in place.

    Returns:
        The same lock, with `snapshot_id` and `licensing_id` that match.
    """
    lock["snapshot_id"] = snapshot_id(lock["content"])
    lock["licensing_id"] = licensing_id(lock["licensing"])
    return lock


def repeated_file(form: dict[str, Any]) -> bytes:
    """Build a file that a vector gives as one byte repeated.

    The form is `{byte_hex, count}`: the byte that `byte_hex` spells, repeated
    `count` times (vector conventions). The file is built once, at its own size,
    and from nothing larger.

    Args:
        form: The vector's `lock_file_repeat` or `recipe_file_repeat`.

    Returns:
        The file's bytes.
    """
    byte, count = bytes.fromhex(form["byte_hex"]), form["count"]
    assert len(byte) == 1, form
    assert type(count) is int, form
    assert count >= 0, form
    return byte * count


def file_of_parts(parts: list[dict[str, Any]]) -> bytes:
    """Build a file that a vector gives as an array of parts.

    Each part is `{text, count}`, and the file is the ASCII bytes of each text
    repeated `count` times, in the order of the array (vector conventions).

    Args:
        parts: The vector's `lock_file_parts`.

    Returns:
        The file's bytes.
    """
    for part in parts:
        assert sorted(part) == ["count", "text"], part
        text, count = part["text"], part["count"]
        assert isinstance(text, str), part
        assert text.isascii(), part
        assert type(count) is int, part
        assert count >= 0, part
    return b"".join(part["text"].encode("ascii") * part["count"] for part in parts)
