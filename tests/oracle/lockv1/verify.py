# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Verifying a whole lock from its records.

This module implements the verifier role of "Conformance", the re-derivation of
"The Derivation Record", and the refusals of "Unknown Sources and Transforms"
in the lock specification (`docs/spec/lock-v1.md`). ADR 0016 and ADR 0027
record the reasons.

A verifier's inputs are the lockfile; for each record set, its schema
description and its records as typed values, here in "The Record Carrier" in
the lock specification; and the bytes of the pinned artifacts. It needs no
network and no provsnap code. `verify_lock` recomputes every root, both IDs,
and each artifact it is given, and reports each value that disagrees with the
lock.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from .artifacts import content_sha256
from .canonical import digest, jcs, text_from_file
from .errors import fail
from .lock import licensing_id, read_lock, snapshot_id
from .records import Schema, carrier_record, check_query_record, check_schema
from .roots import data_root, license_root, record_set_digest
from .rules import interval, outcome
from .values import convert, load_carrier


@dataclass(frozen=True, slots=True)
class RecordSetInput:
    """What verifies one record set.

    Attributes:
        schema: The parsed schema description.
        records: The records, one carrier object each, `_license` included.
    """

    schema: object
    records: Sequence[object]


@dataclass(slots=True)
class Report:
    """What `verify_lock` recomputed, and each disagreement.

    Attributes:
        snapshot_id: `digest(JCS(content))`.
        licensing_id: `digest(JCS(licensing))`.
        record_sets: The recomputed values of each verified record set.
        artifacts: The recomputed `content_sha256` of each given artifact.
        mismatches: Each recomputed value that the lock or the input contradicts.
        unverified: The record sets and pinned artifacts of the lock that no
            input covered. While it is not empty, `ok` is false.
    """

    snapshot_id: str
    licensing_id: str
    record_sets: list[dict[str, object]] = field(default_factory=list)
    artifacts: list[dict[str, object]] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether every record set was verified, all agreeing."""
        return not self.mismatches and not self.unverified

    def as_json(self) -> dict[str, object]:
        """Write the report as a JSON object.

        Returns:
            The report's members, with `ok`.
        """
        return {
            "ok": self.ok,
            "snapshot_id": self.snapshot_id,
            "licensing_id": self.licensing_id,
            "record_sets": self.record_sets,
            "artifacts": self.artifacts,
            "mismatches": self.mismatches,
            "unverified": self.unverified,
        }


def read_json_lines(data: bytes) -> list[object]:
    """Read a file of records in the carrier.

    Args:
        data: The file's bytes: one JSON object per line, each line ended by a
            linefeed; an empty file for an empty record set.

    Returns:
        The parsed lines, with number tokens kept as text.

    Raises:
        LockV1Error: `canonical.type_mismatch` for a last line without its linefeed,
            a blank line, or a line that is not JSON; `canonical.invalid_unicode` for
            a line that is not UTF-8 or that starts with a byte-order mark; and
            `record.column_mismatch` for a member that occurs twice.
    """
    if data and not data.endswith(b"\n"):
        fail("canonical.type_mismatch", "a carrier line ends with a line feed")
    # Each line is a whole text input of its own.
    return [load_carrier(text_from_file(line)) for line in data.split(b"\n")[:-1]]


def verify_lock(
    lock_file: bytes,
    record_sets: Mapping[str, RecordSetInput],
    artifacts: Mapping[tuple[str, str], bytes] | None = None,
    described_files: Sequence[bytes] = (),
) -> Report:
    """Recompute every digest of a lock from its data.

    The lock is read strictly first, so a lock whose IDs do not match its
    members is rejected before any record is read.

    Args:
        lock_file: The lockfile's bytes.
        record_sets: The inputs of each record set, by name.
        artifacts: Pinned artifacts' bytes, by source ID and filename.
        described_files: Files that records describe through a
            `structure.file` column; each must be one a record pins.

    Returns:
        The recomputed values and every disagreement.

    Raises:
        LockV1Error: The codes of `read_lock` for the lock, and of
            `recompute_record_set` for the inputs of a record set.
    """
    lock = read_lock(lock_file)
    content = _members(lock["content"])
    licensing = _members(lock["licensing"])
    report = Report(snapshot_id(content), licensing_id(licensing))
    queries = _queries(content)
    entries = [_members(entry) for entry in _items(content["record_sets"])]
    assessed = [_members(item) for item in _items(licensing["record_sets"])]
    listed = {str(_members(a)["content_sha256"]) for a in _items(content["artifacts"])}
    listed |= {
        str(_members(ref)["digest"])
        for entry in entries
        for ref in _items(entry["derived_from"])
    }
    described: dict[str, str] = {}
    for entry, assessment in zip(entries, assessed, strict=True):
        name = str(entry["name"])
        if name not in record_sets:
            report.unverified.append(name)
            continue
        found = recompute_record_set(record_sets[name], queries.get(name))
        problems = cast("list[str]", found.pop("problems"))
        report.mismatches.extend(f"{name}: {problem}" for problem in problems)
        for file_digest in cast("list[str]", found.pop("described")):
            described[file_digest] = name
            if file_digest in listed:
                report.mismatches.append(
                    f"{name}: the described file {file_digest} is listed as an input"
                )
        report.record_sets.append({"name": name, **found})
        claimed = {
            "records": entry["records"],
            "schema_sha256": entry["schema_sha256"],
            "root_sha256": entry["root_sha256"],
            "license_root_sha256": assessment["license_root_sha256"],
            "licenses": assessment["licenses"],
        }
        report.mismatches.extend(
            f"{name}: {member} is {value!r} in the lock, {found[member]!r} recomputed"
            for member, value in claimed.items()
            if found[member] != value
        )
    known = {str(entry["name"]) for entry in entries}
    report.mismatches.extend(
        f"{name}: not a record set of the lock"
        for name in sorted(record_sets.keys() - known)
    )
    pinned = {
        (str(item["source"]), str(item["name"])): item["content_sha256"]
        for item in map(_members, _items(content["artifacts"]))
    }
    for (source, name), data in sorted((artifacts or {}).items()):
        recomputed = content_sha256(data)
        report.artifacts.append(
            {"source": source, "name": name, "content_sha256": recomputed}
        )
        if pinned.get((source, name)) != recomputed:
            report.mismatches.append(
                f"artifact {source}/{name}: {pinned.get((source, name))!r} in the lock,"
                f" {recomputed!r} recomputed"
            )
    # A pinned artifact that was not given was not verified.
    report.unverified.extend(
        f"artifact {source}/{name}"
        for source, name in sorted(pinned.keys() - (artifacts or {}).keys())
    )
    for data in described_files:
        recomputed = content_sha256(data)
        report.artifacts.append(
            {"described_by": described.get(recomputed), "content_sha256": recomputed}
        )
        if recomputed not in described:
            report.mismatches.append(f"described file {recomputed}: no record pins it")
    return report


def recompute_record_set(
    given: RecordSetInput, query: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Recompute a record set's digests from its records.

    Args:
        given: The schema description and the records.
        query: The ChEMBL query that declares the record set, whose `_id` and
            public-date rules each record must then follow.

    Returns:
        `records`, `schema_sha256`, `root_sha256`,
        `license_root_sha256`, the `licenses` counts, the
        `record_set_digest`, `described`: the `content_sha256` of each
        file its records describe, and `problems`: each stored value that
        the recomputation contradicts.

    Raises:
        LockV1Error: The codes of `check_schema` for the description and of `index_row`
            for a record, and `record.duplicate_id` for an `_id` that occurs twice.
    """
    schema = check_schema(given.schema)
    rows: list[dict[str, object]] = []
    problems: list[str] = []
    files = [n for n, f in schema.fields.items() if f.role == "structure.file"]
    described: set[str] = set()
    for record in given.records:
        # `index_row` rejects a record that is not an object before any `.get`.
        values = cast("dict[str, object]", record)
        row = index_row(schema, values)
        stored = values.get("_record_sha256")
        if stored is not None and stored != row["_record_sha256"]:
            problems.append(f"{row['_id']}: stored _record_sha256 is {stored!r}")
        if query is not None:
            _check_query_record(query, schema, values)
        described |= {str(values[n]) for n in files if values[n] is not None}
        rows.append(row)
    root, licenses_root = data_root(rows), license_root(rows)
    counts = Counter(str(row["_license"]) for row in rows)
    return {
        "records": len(rows),
        "schema_sha256": schema.sha256,
        "root_sha256": root,
        "license_root_sha256": licenses_root,
        "licenses": dict(sorted(counts.items())),
        "record_set_digest": record_set_digest(root, schema.sha256, licenses_root),
        "described": sorted(described),
        "problems": problems,
    }


def index_row(schema: Schema, record: Mapping[str, object]) -> dict[str, object]:
    """Build a record's index row from its carrier object.

    Args:
        schema: The record set's validated schema.
        record: One parsed carrier line.

    Returns:
        Its `_id`, `_record_sha256`, `_public_on`, `_public_precision`,
        and `_license`.

    Raises:
        LockV1Error: The codes of `carrier_record`.
    """
    hashed = carrier_record(schema, record)
    license_id = record["_license"]
    return {
        "_id": hashed["_id"],
        "_record_sha256": digest(jcs(hashed)),
        "_public_on": hashed["_public_on"],
        "_public_precision": hashed["_public_precision"],
        "_license": license_id,
    }


def _check_query_record(
    query: Mapping[str, object], schema: Schema, record: Mapping[str, object]
) -> None:
    """Check a query record against its own columns."""
    typed = {
        name: convert(field.type_name, record[name])
        for name, field in schema.fields.items()
    }
    # The three standard columns are compared in their carrier form: an `_id` and
    # a date string, not the day count that `convert` gives a `date32`.
    standard = {
        name: record[name] for name in ("_id", "_public_on", "_public_precision")
    }
    check_query_record(query, typed | standard)


def rederive(
    transform: Mapping[str, object], rows: Sequence[Mapping[str, object]]
) -> tuple[list[Mapping[str, object]], dict[str, int] | None]:
    """Apply a version 1 derivation transform to an input's index rows.

    Args:
        transform: The derived record set's `transform` member.
        rows: The input record set's index rows, from `index_row`.

    Returns:
        The rows that the transform keeps, and the `excluded` counts of
        `provsnap.window` (`None` for `provsnap.license_filter`).

    Raises:
        LockV1Error: `lock.unknown_transform` for any other transform or version,
            and the codes of `outcome` for a record's date or the window.
    """
    transform_id, version = transform["id"], transform["version"]
    params = _members(transform["params"])
    if (transform_id, version) == ("provsnap.window", 1):
        since, before = params["since"], params["before"]
        kept: list[Mapping[str, object]] = []
        excluded = {"imprecise": 0, "undated": 0}
        for row in rows:
            span = interval(row["_public_on"], row["_public_precision"])
            result = outcome(
                span,
                since if isinstance(since, str) else None,
                before if isinstance(before, str) else None,
            )
            if result == "pass":
                kept.append(row)
            elif result in excluded:
                excluded[result] += 1
        return kept, excluded
    if (transform_id, version) == ("provsnap.license_filter", 1):
        allowed = set(_items(params["licenses"]))
        return [row for row in rows if row["_license"] in allowed], None
    fail("lock.unknown_transform", f"{transform_id} version {version}")


def check_usable(
    lock: Mapping[str, object],
    operation: str,
    known_sources: Iterable[str] = (),
    known_transforms: Iterable[tuple[str, int]] = (),
) -> None:
    """Refuse an operation that needs what this reader lacks.

    Args:
        lock: A lock that `read_lock` has accepted.
        operation: `plan_fetch` or `re_derive`.
        known_sources: The source IDs the reader implements.
        known_transforms: The transform IDs and versions the reader implements.

    Raises:
        LockV1Error: `lock.unknown_source` for a fetch plan that needs a source the
            reader lacks, and `lock.unknown_transform` for a re-derivation that needs
            a transform or version it lacks.
        ValueError: For an operation other than `plan_fetch` and `re_derive`.
    """
    content = _members(lock["content"])
    sources, transforms = set(known_sources), set(known_transforms)
    if operation == "plan_fetch":
        for source in map(_members, _items(content["sources"])):
            if source["id"] not in sources:
                fail("lock.unknown_source", str(source["id"]))
    elif operation == "re_derive":
        for entry in map(_members, _items(content["record_sets"])):
            step = _members(entry["transform"])
            if (step["id"], step["version"]) not in transforms:
                fail(
                    "lock.unknown_transform", f"{step['id']} version {step['version']}"
                )
    else:
        message = f"no such operation: {operation}"
        raise ValueError(message)


def _queries(content: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    """Map each ChEMBL query record set's name to its query."""
    found: dict[str, Mapping[str, object]] = {}
    for source in map(_members, _items(content["sources"])):
        if source["id"] == "chembl":
            options = _members(_members(source["select"])["options"])
            for query in map(_members, _items(options["queries"])):
                found[f"chembl.{query['name']}"] = query
    return found


def _members(value: object) -> dict[str, object]:
    """View a lock member that reading has checked as an object."""
    return cast("dict[str, object]", value)


def _items(value: object) -> list[object]:
    """View a lock member that reading has checked as an array."""
    return cast("list[object]", value)
