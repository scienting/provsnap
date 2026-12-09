# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The verifier's public entry point, and the rules that keep it independent.

The example lock of "Example Locks (Informative)" in the lock specification
(`docs/spec/lock-v1.md`) is written to files with the records, schemas, and
release file behind it, all taken from the vectors, and verified the way a third
party would verify it. ADR 0016 sets the rules that keep the verifier
independent. The other tests check rules of the specification one at a time,
and each states its rule in its docstring.
"""

import ast
import copy
import itertools
import json
import re
import runpy
import string
import struct
import subprocess
import sys
import tomllib
import tracemalloc
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, cast, override

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oracle.example import (
    EXAMPLE,
    VECTORS,
    file_of_parts,
    record_set_sources,
    release_file,
    with_ids,
)
from oracle.lockv1 import (
    CODES,
    ORIGINS,
    LockV1Error,
    Number,
    PubChemRequest,
    UpstreamError,
    account_pubchem,
    assign_license,
    carrier_record,
    check_id_file,
    check_index,
    check_registry_license_ids,
    check_same_ids,
    check_schema,
    check_selection_parts,
    data_root,
    exit_code,
    format_float,
    gunzip,
    index_leaves,
    interval,
    interval_object,
    is_reserved_license,
    jcs,
    json_depth,
    license_root,
    licensing_id,
    load_carrier,
    load_rules,
    map_value,
    parse_lock_json,
    pass_shows,
    payload_text,
    pubchem_selection,
    query_id,
    query_names,
    query_sources,
    read_lock,
    read_recipe_file,
    read_schema,
    read_toml_1_0,
    recipe_query_text,
    record_object,
    snapshot_id,
    stated_parts,
    text_nests_too_deep,
    toml_1_0_fault,
    toml_as_json,
    type_of_arrow,
    utc_day,
    verdict,
)
from oracle.lockv1.canonical import shortest_digits
from oracle.lockv1.cli import INPUT_ERROR, INTEGRITY_FAILURE, main
from oracle.lockv1.lock import check_structure

VERIFIER_DIR = Path(__file__).resolve().parent / "lockv1"

type Edit = Callable[[dict[str, Any]], object]
"""A change to a copy of the example lock."""


def _example_files(directory: Path, lock: dict[str, Any] | None = None) -> list[str]:
    """Write the example lock and its inputs, and return the verifier's arguments."""
    lock = copy.deepcopy(EXAMPLE["input"]["lock"]) if lock is None else lock
    (directory / "snapshot.lock").write_text(
        json.dumps(lock, indent=2), encoding="utf-8"
    )
    argv = [str(directory / "snapshot.lock")]
    for name, source in record_set_sources(EXAMPLE["computed_from"]).items():
        schema, records = directory / f"{name}.schema.json", directory / f"{name}.jsonl"
        schema.write_text(json.dumps(source.schema), encoding="utf-8")
        lines = (json.dumps(record) for record in source.records)
        records.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        argv += ["--record-set", name, str(schema), str(records)]
        for entry, data in source.described.items():
            described = directory / f"{entry}.cif"
            described.write_bytes(data)
            argv += ["--described-file", str(described)]
    release = directory / "chembl_37_sqlite.tar.gz"
    release.write_bytes(release_file(EXAMPLE["computed_from"]))
    return [*argv, "--artifact", "chembl", "chembl_37_sqlite.tar.gz", str(release)]


def _run(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    status = main(argv)
    return status, json.loads(capsys.readouterr().out)


def test_the_example_lock_verifies_from_its_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every root, both IDs, and the release file recompute to the lock's values."""
    status, report = _run(_example_files(tmp_path), capsys)
    assert (status, report["ok"], report["mismatches"]) == (0, True, [])
    assert report["snapshot_id"] == EXAMPLE["sha256"]
    assert report["licensing_id"] == EXAMPLE["input"]["lock"]["licensing_id"]
    assert [entry["name"] for entry in report["record_sets"]] == [
        "chembl.egfr_activities",
        "pubchem.compounds",
        "rcsb.entries",
        "rcsb.files",
    ]
    entries = {entry["name"]: entry for entry in report["record_sets"]}
    assert (
        entries["rcsb.entries"]["record_set_digest"]
        == VECTORS["record-set-digest-entries"]["sha256"]
    )
    assert report["artifacts"][0] == {
        "source": "chembl",
        "name": "chembl_37_sqlite.tar.gz",
        "content_sha256": VECTORS["art-lock-example-release-file"]["sha256"],
    }
    assert [item.get("described_by") for item in report["artifacts"][1:]] == [
        "rcsb.files",
        "rcsb.files",
    ]


def test_a_value_that_starts_with_a_byte_order_mark_is_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`U+FEFF` inside a value is an ordinary character.

    The record is read and hashed, so its changed title moves the data root: an
    integrity failure, not a rejected input.
    """
    argv = _example_files(tmp_path)
    records = tmp_path / "rcsb.entries.jsonl"
    text = records.read_text(encoding="utf-8")
    records.write_text(
        text.replace('"Synthetic entry one"', '"\ufeffSynthetic entry one"', 1)
    )
    status, report = _run(argv, capsys)
    assert status == INTEGRITY_FAILURE
    assert [m.split(" ")[:2] for m in report["mismatches"]] == [
        ["rcsb.entries:", "root_sha256"]
    ]


def test_a_changed_record_is_an_integrity_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hashed value that differs from the one locked changes the data root."""
    argv = _example_files(tmp_path)
    records = tmp_path / "rcsb.entries.jsonl"
    records.write_text(
        records.read_text().replace("Synthetic entry one", "Synthetic entry 1")
    )
    status, report = _run(argv, capsys)
    assert status == INTEGRITY_FAILURE
    assert [m.split(":")[0] for m in report["mismatches"]] == ["rcsb.entries"]
    assert "root_sha256" in report["mismatches"][0]


def test_a_changed_license_moves_only_the_licensing_side(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record's license moves its license root and counts, never its data root."""
    argv = _example_files(tmp_path)
    records = tmp_path / "rcsb.entries.jsonl"
    lines = records.read_text().splitlines()
    first = json.loads(lines[0]) | {"_license": "CC-BY-4.0"}
    records.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
    status, report = _run(argv, capsys)
    assert status == INTEGRITY_FAILURE
    members = sorted(m.split(" ")[1] for m in report["mismatches"])
    assert members == ["license_root_sha256", "licenses"]


def test_an_edited_lock_is_rejected_before_any_record_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock whose content no longer matches its snapshot ID exits with status 4."""
    lock = copy.deepcopy(EXAMPLE["input"]["lock"])
    lock["content"]["version"] = "0.1.1"
    status, report = _run(_example_files(tmp_path, lock), capsys)
    assert (status, report["error"]) == (INTEGRITY_FAILURE, "lock.snapshot_id_mismatch")


def test_a_lock_with_recomputed_ids_still_needs_matching_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Recomputing both IDs after an edit cannot hide the edit from the records."""
    lock = copy.deepcopy(EXAMPLE["input"]["lock"])
    lock["content"]["record_sets"][1]["records"] = 4
    lock["licensing"]["record_sets"][1]["licenses"]["LicenseRef-NCBI-public-domain"] = 4
    lock["snapshot_id"] = snapshot_id(lock["content"])
    lock["licensing_id"] = licensing_id(lock["licensing"])
    status, report = _run(_example_files(tmp_path, lock), capsys)
    assert status == INTEGRITY_FAILURE
    assert sorted(m.split(" ")[1] for m in report["mismatches"]) == [
        "licenses",
        "records",
    ]


def test_a_missing_or_rejected_input_is_an_input_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing record set, or a record the specification rejects, exits with 2."""
    argv = _example_files(tmp_path)
    flag = argv.index("--record-set")
    status, report = _run(argv[:flag] + argv[flag + 4 :], capsys)
    assert (status, report["unverified"]) == (INPUT_ERROR, ["chembl.egfr_activities"])
    # A pinned artifact that was not given leaves the lock unverified too.
    flag = argv.index("--artifact")
    status, report = _run(argv[:flag] + argv[flag + 4 :], capsys)
    assert (status, report["ok"], report["mismatches"]) == (INPUT_ERROR, False, [])
    assert report["unverified"] == ["artifact chembl/chembl_37_sqlite.tar.gz"]
    records = tmp_path / "rcsb.entries.jsonl"
    records.write_text(records.read_text().replace('"day"', '"week"', 1))
    status, report = _run(argv, capsys)
    assert (status, report["error"]) == (INPUT_ERROR, "date.invalid")
    for content, code in [
        (b"{\n", "canonical.type_mismatch"),  # Not JSON
        (b"\n", "canonical.type_mismatch"),  # A blank line
        (b"\xef\xbb\xbf{}\n", "canonical.invalid_unicode"),  # A byte-order mark
        (b'{"a": "\xff"}\n', "canonical.invalid_unicode"),  # Not UTF-8
        (records.read_bytes().rstrip(b"\n"), "canonical.type_mismatch"),  # No final LF
    ]:
        records.write_bytes(content)
        status, report = _run(argv, capsys)
        assert (status, report["error"]) == (INPUT_ERROR, code), content


def test_a_described_file_that_no_record_pins_is_a_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A described file must be one whose digest a record holds."""
    argv = _example_files(tmp_path)
    stray = tmp_path / "stray.cif"
    stray.write_bytes(b"data_stray\n")
    status, report = _run([*argv, "--described-file", str(stray)], capsys)
    assert status == INTEGRITY_FAILURE
    assert [m.split(":")[0] for m in report["mismatches"]] == ["described file sha256"]


@pytest.mark.parametrize(
    ("file", "edit", "code"),
    [
        (
            # A number token is never a string.
            "pubchem.compounds.jsonl",
            lambda text: text.replace(
                '"_license": "LicenseRef-NCBI-public-domain"', '"_license": 5', 1
            ),
            "record.invalid_value",
        ),
        (
            # A number is never an attribute string.
            "pubchem.compounds.schema.json",
            lambda text: text.replace('"unit": "Da"', '"unit": 1'),
            "schema.invalid_field",
        ),
        (
            # A schema file is a JSON document with no repeated key.
            "pubchem.compounds.schema.json",
            lambda text: text.replace('{"fields": ', '{"fields": [], "fields": ', 1),
            "canonical.duplicate_key",
        ),
        (
            # _license holds one license ID.
            "pubchem.compounds.jsonl",
            lambda text: text.replace(
                '"_license": "LicenseRef-NCBI-public-domain"',
                '"_license": "MIT OR Apache-2.0"',
                1,
            ),
            "record.invalid_value",
        ),
    ],
    ids=[
        "number-as-license",
        "number-as-unit",
        "repeated-schema-key",
        "license-expression",
    ],
)
def test_an_input_file_of_the_wrong_form_is_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    file: str,
    edit: Callable[[str], str],
    code: str,
) -> None:
    """Each value is read in the one JSON form its rule names."""
    argv = _example_files(tmp_path)
    path = tmp_path / file
    edited = edit(path.read_text(encoding="utf-8"))
    assert edited != path.read_text(encoding="utf-8")
    path.write_text(edited, encoding="utf-8")
    status, report = _run(argv, capsys)
    assert (status, report["error"]) == (INPUT_ERROR, code)


def _edited_example(edit: Edit) -> dict[str, Any]:
    """Apply an edit to a copy of the example lock, then recompute both IDs."""
    lock = copy.deepcopy(EXAMPLE["input"]["lock"])
    edit(lock)
    return with_ids(lock)


def test_a_described_file_listed_as_an_input_is_a_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file that a record describes is never an artifact or input.

    A bare lock cannot show which files its records describe, so the reader
    accepts this lock, and the verifier, which reads the records, rejects it.
    """
    pinned = VECTORS["root-data-files"]["input"]["records"][0]["content_sha256"]

    def list_described_file(lock: dict[str, Any]) -> None:
        content = lock["content"]
        content["artifacts"].append(
            {"source": "rcsb", "name": "pdb_00001abc.cif.gz", "content_sha256": pinned}
        )
        content["record_sets"][0]["derived_from"].append(
            {"kind": "artifact", "digest": pinned}
        )
        content["record_sets"][0]["derived_from"].sort(key=lambda r: r["digest"])

    status, report = _run(
        _example_files(tmp_path, _edited_example(list_described_file)), capsys
    )
    assert status == INTEGRITY_FAILURE
    assert report["mismatches"] == [
        f"rcsb.files: the described file {pinned} is listed as an input"
    ]


@pytest.mark.parametrize(
    ("edit", "member"),
    [
        (
            # `share_alike_conflict` without `share_alike_required`.
            lambda lock: lock["licensing"]["verdict"].update(
                verdict="blocked",
                share_alike="not_required",
                reason_codes=["attribution_required", "share_alike_conflict"],
            ),
            "licensing.verdict.reason_codes[1]",
        ),
        (
            # `rcsb.files` lists an input, though it only describes files.
            lambda lock: lock["content"]["record_sets"][3].update(
                inputs="listed",
                derived_from=[
                    {
                        "kind": "record_set",
                        "digest": lock["content"]["record_sets"][2]["root_sha256"],
                    }
                ],
            ),
            "content.record_sets[3]",
        ),
        (
            # One `rcsb` ID in a non-canonical form, the selection otherwise intact.
            lambda lock: lock["content"]["sources"][2]["select"].update(
                ids=["1ABC", "pdb_00001hhb", "pdb_00002def", "pdb_00003ghi"]
            ),
            "content.sources[2].select.ids[0]",
        ),
        (
            # A record set that `pubchem` does not have.
            lambda lock: lock["content"]["sources"][1]["select"].update(
                record_sets=["compounds", "properties"]
            ),
            "content.sources[1].select.record_sets[1]",
        ),
    ],
    ids=[
        "combined-code-without-its-part",
        "rcsb-files-with-an-input",
        "rcsb-id-grammar",
        "pubchem-record-set",
    ],
)
def test_a_reader_rule_rejects_a_lock_with_that_one_defect(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    edit: Edit,
    member: str,
) -> None:
    """Each reader rule rejects a lock that breaks it, and nothing else.

    The rules are those of "The Lock Document" in the lock specification.
    """
    status, report = _run(_example_files(tmp_path, _edited_example(edit)), capsys)
    assert (status, report["error"]) == (INPUT_ERROR, "lock.invalid_structure")
    assert report["detail"].split(": ")[0] == member


def _named_window(select: dict[str, Any]) -> None:
    """Turn linked compounds off, and test the named compounds by a window."""
    select["options"]["headings"].update(linked_compounds=False, missing=[])
    select["window"] = {
        "role": "date.public",
        "since": "2004-01-01",
        "before": None,
        "closed": None,
        "excluded": {"imprecise": 0, "undated": 0},
    }


def _no_named_compound(select: dict[str, Any]) -> None:
    """Leave out the named-compound part, and with it `select.ids`."""
    select.update(ids=None, missing=[])
    select["options"]["compounds"] = None


@pytest.mark.parametrize(
    "edit",
    [
        lambda select: select["options"]["compounds"].update(
            all_headings=True, headings=[]
        ),
        _no_named_compound,
        lambda select: select["options"]["headings"].update(
            linked_compounds=False, missing=[]
        ),
        _named_window,
        lambda select: select["options"]["headings"]["missing"].append(
            {"id": "3672", "reason": "not_found"}
        ),
        lambda select: select["options"]["assays"]["sources"].update(
            exclude=None, include=["NCGC", "SRMLSC"]
        ),
        lambda select: select["options"].update(
            registry={"version": "2027.1.0", "sha256": _DIGEST}
        ),
    ],
    ids=[
        "all-headings",
        "no-named-compound",
        "linked-compounds-off",
        "window-on-named-compounds",
        "one-compound-in-two-lists",
        "include-filter",
        "another-label-registry",
    ],
)
def test_a_pubchem_selection_that_keeps_its_rules_is_read(edit: Edit) -> None:
    """The reader accepts each of these forms, which the `pubchem` rules allow.

    The rules are those of "Options of the Built-in Sources" in the lock
    specification, and the rejected vectors show each one broken.
    """
    lock = copy.deepcopy(VECTORS["lock-pubchem-parts"]["input"]["lock"])
    edit(lock["content"]["sources"][0]["select"])
    read_lock(json.dumps(with_ids(lock)).encode())


@pytest.mark.parametrize(
    ("tier", "derived"), [("forward", False), ("exact", True)], ids=["made", "derived"]
)
def test_the_bioactivity_tiers_bind_a_lock_with_no_parent(
    tier: str, *, derived: bool
) -> None:
    """The tiers of the bioactivity record sets bind a lock made from a recipe.

    There `pubchem.bioactivity_summaries` may be `forward`. A derived lock takes
    the tiers of its input record sets, so the rule does not bind it.
    """
    lock = copy.deepcopy(VECTORS["lock-pubchem-parts"]["input"]["lock"])
    content = lock["content"]
    (summaries,) = (
        entry
        for entry in content["record_sets"]
        if entry["name"] == "pubchem.bioactivity_summaries"
    )
    summaries["tier"] = tier
    if derived:
        reference = {"kind": "record_set", "digest": _DIGEST}
        content.update(sources=[], parents=[_DIGEST])
        for entry in content["record_sets"]:
            entry.update(inputs="listed", derived_from=[reference])
    read_lock(json.dumps(with_ids(lock)).encode())


def _no_part(select: dict[str, Any]) -> None:
    """Leave out all three parts, and with them `select.ids`."""
    select.update(ids=None, missing=[])
    select["options"].update(assays=None, compounds=None, headings=None)


@pytest.mark.parametrize(
    ("edit", "member"),
    [
        (_no_part, "options"),
        (
            lambda select: select["options"]["headings"].update(linked_compounds=1),
            "options.headings.linked_compounds",
        ),
        (
            lambda select: select["options"]["compounds"].update(all_headings="yes"),
            "options.compounds.all_headings",
        ),
    ],
    ids=["no-part", "linked-compounds-not-boolean", "all-headings-not-boolean"],
)
def test_a_pubchem_reader_rule_that_no_vector_reaches(edit: Edit, member: str) -> None:
    """Each rule rejects a lock that breaks it, naming the member.

    No vector can break the first alone: a lock with no part also leaves its
    record sets unfed. The rules are those of "Options of the Built-in Sources"
    in the lock specification.
    """
    lock = copy.deepcopy(VECTORS["lock-pubchem-parts"]["input"]["lock"])
    edit(lock["content"]["sources"][0]["select"])
    with pytest.raises(LockV1Error) as caught:
        read_lock(json.dumps(with_ids(lock)).encode())
    assert caught.value.code == "lock.invalid_structure"
    path = caught.value.detail.split(": ")[0]
    assert path == f"content.sources[0].select.{member}"


def _vector_lock(vector_id: str) -> dict[str, Any]:
    """Apply a vector's changes to the example lock, before the IDs are set."""
    given = VECTORS[vector_id]["input"]
    assert given["base_vector"] == EXAMPLE["id"]
    lock = copy.deepcopy(EXAMPLE["input"]["lock"])
    for change in given["changes"]:
        *steps, last = change["path"]
        parent = lock
        for step in steps:
            parent = parent[step]
        if isinstance(parent, list) and last == len(parent):
            parent.append(copy.deepcopy(change["new_value"]))
        else:
            parent[last] = copy.deepcopy(change["new_value"])
    return lock


@pytest.mark.parametrize(
    ("names", "code"),
    [
        (("A", "B", "C"), None),
        (("a", "a", "b"), "lock.unsafe_name"),
        (("A", "B", "a"), "lock.unsafe_name"),
        (("a", "A", "b"), "lock.invalid_structure"),
        (("a", "a", "a/"), "lock.unsafe_name"),
    ],
    ids=[
        "distinct",
        "one-letter-twice",
        "case-apart",
        "unsorted-and-case",
        "two-faults",
    ],
)
def test_every_two_names_of_one_source_are_compared(
    names: tuple[str, str, str], code: str | None
) -> None:
    """Names of one source are compared as ASCII lowercase, wherever they stand.

    One letter twice is one name twice. A lock out of order is rejected for its
    order, because the filename rules come after every other rule of the
    structure. The rules are those of "The Lock Document: Artifacts" in the
    lock specification.
    """
    lock = _vector_lock("read-artifact-names-differ-only-in-case-not-adjacent-rejected")
    artifacts = lock["content"]["artifacts"]
    assert [artifact["source"] for artifact in artifacts] == ["chembl"] * 3
    for artifact, name in zip(artifacts, names, strict=True):
        artifact["name"] = name
    data = json.dumps(with_ids(lock)).encode()
    if code is None:
        read_lock(data)
        return
    with pytest.raises(LockV1Error) as caught:
        read_lock(data)
    assert caught.value.code == code
    # Of two faults of a filename, either may be named.
    assert caught.value.detail.startswith("content.artifacts")


def _unsafe_artifact_name(lock: dict[str, Any]) -> None:
    lock["content"]["artifacts"][0]["name"] = ".."


def _unsafe_manifest_name(lock: dict[str, Any]) -> None:
    lock["context"]["retrieval_manifest"]["name"] = ".."


def _registry_version(lock: dict[str, Any]) -> None:
    lock["licensing"]["registry"]["version"] = 7


def _platform(lock: dict[str, Any]) -> None:
    lock["context"]["environment"]["platform"] = "linux 64"


def _retrievals(lock: dict[str, Any]) -> None:
    lock["context"]["retrievals"].reverse()


def _created_at(lock: dict[str, Any]) -> None:
    lock["context"]["created_at"] = "2026-11-28"


@pytest.mark.parametrize(
    ("name", "fault", "member"),
    [
        (name, fault, member)
        for name, (fault, member) in itertools.product(
            (_unsafe_artifact_name, _unsafe_manifest_name),
            (
                (_registry_version, "licensing.registry.version"),
                (_platform, "context.environment.platform"),
                (_retrievals, "context.retrievals"),
                (_created_at, "context.created_at"),
            ),
        )
    ],
    ids=[
        f"{name}-{fault}"
        for name, fault in itertools.product(
            ("artifact", "manifest"),
            ("registry-version", "platform", "retrievals", "created-at"),
        )
    ],
)
def test_a_bad_name_and_another_fault_is_a_fault_of_the_structure(
    name: Edit, fault: Edit, member: str
) -> None:
    """The filename rules come after every other rule, in any part of a lock.

    So a bad name beside a fault in `licensing` or in `context` is
    `lock.invalid_structure`, which names the other fault, while each alone has
    its own condition. The rule is that of "The Lock Document: Artifacts" in
    the lock specification.
    """
    for edits, code in (
        ([name], "lock.unsafe_name"),
        ([fault], "lock.invalid_structure"),
        ([name, fault], "lock.invalid_structure"),
    ):
        lock = copy.deepcopy(EXAMPLE["input"]["lock"])
        for edit in edits:
            edit(lock)
        with pytest.raises(LockV1Error) as caught:
            read_lock(json.dumps(with_ids(lock)).encode())
        assert caught.value.code == code
        if code == "lock.invalid_structure":
            assert caught.value.detail.split(": ")[0] == member


_OUTSIDE_ASCII = (0x80, 0xA0, 0xE9, 0xFFFD, 0x1F600)
"""Code points outside ASCII: a control, a space, a letter, and two others."""


@pytest.mark.parametrize(
    ("member", "path"),
    [
        (("content", "artifacts", 0, "name"), "content.artifacts[0].name"),
        (("context", "retrieval_manifest", "name"), "context.retrieval_manifest.name"),
    ],
    ids=["artifact", "manifest"],
)
def test_a_filename_holds_printable_ascii_but_a_space_and_a_separator(
    member: tuple[str | int, ...], path: str
) -> None:
    """Every ASCII character, and a few beyond it, between two letters of a name.

    A filename holds `!` to `~` but `/` and the backslash; the space, every
    control character, `U+007F` among them, and every character outside ASCII
    are filename faults. The rule is that of "The Lock Document: Artifacts" in the
    lock specification.
    """
    *parents, last = member
    found = {}
    for point in [*range(128), *_OUTSIDE_ASCII]:
        lock = copy.deepcopy(EXAMPLE["input"]["lock"])
        parent: Any = lock
        for step in parents:
            parent = parent[step]
        parent[last] = f"x{chr(point)}y"
        try:
            read_lock(json.dumps(with_ids(lock)).encode())
        except LockV1Error as error:
            found[point] = (error.code, error.detail.split(": ")[0])
        else:
            found[point] = None
    allowed = set(range(0x21, 0x7F)) - {ord("/"), ord("\\")}
    assert found == {
        point: None if point in allowed else ("lock.unsafe_name", path)
        for point in found
    }


@pytest.mark.parametrize("name", ["RELEASE.tar.gz", "release.tar.gz"])
def test_two_sources_may_hold_one_name(name: str) -> None:
    """The case rule is per source, so two sources may even hold one name."""
    lock = _vector_lock("lock-filename-case-in-two-sources")
    artifacts = lock["content"]["artifacts"]
    assert [artifact["source"] for artifact in artifacts] == ["chembl", "pubchem"]
    artifacts[1]["name"] = name
    assert read_lock(json.dumps(with_ids(lock)).encode())["content"] == lock["content"]


_NAME_FIRST = frozenset(string.ascii_lowercase + string.digits)
"""The characters that may start a recipe name: ASCII lowercase letters and digits."""

_NAME_LATER = _NAME_FIRST | frozenset("._-")
"""The characters that may follow the first: those, `.`, `_`, and `-`."""

_NAME_LOOKALIKES = (0xB2, 0x131, 0x17F, 0x663, 0x2010, 0x2024, 0x212A, 0x2215, 0xFF41)
"""Code points outside ASCII that a reader could take for those of a recipe name.

Five of them, `U+00B2`, `U+0131`, `U+017F`, `U+0663`, and `U+212A`, are a digit
or a letter to a class wider than ASCII or to case folding. The other four,
`U+2010`, `U+2024`, `U+2215`, and `U+FF41`, look like a hyphen, a full stop, a
slash, or a letter.
"""

_NAMED_LOCKS = ("lock-snapshot-id", "lock-derived-window")
"""A lock made from a recipe, and a lock derived from it, which keeps its name."""

_ABSOLUTE = "/tmp/x"  # noqa: S108 - a recipe name to reject, never a path to open
"""An absolute path, as a recipe name."""

_RECIPE_NAMES_READ = [
    pytest.param("a", id="one-letter"),
    pytest.param("0", id="one-digit"),
    pytest.param("egfr-affinity", id="example"),
    pytest.param("0.1_a-b", id="every-class"),
    pytest.param("a..b", id="two-full-stops-inside"),
    pytest.param("a" * 64, id="64-letters"),
    pytest.param("9" + "._-" * 21, id="64-characters-mostly-punctuation"),
]
"""Recipe names that match the pattern, the longest among them."""

_RECIPE_NAMES_REJECTED = [
    pytest.param("", id="empty"),
    pytest.param("a" * 65, id="65-letters"),
    pytest.param("9" + "._-" * 21 + "a", id="65-characters-mostly-punctuation"),
    pytest.param("a" * 4096, id="4096-letters"),
    pytest.param("../../x", id="two-levels-up"),
    pytest.param(_ABSOLUTE, id="absolute"),
    pytest.param(".", id="dot"),
    pytest.param("..", id="dot-dot"),
    pytest.param("./x", id="relative"),
    pytest.param("a/b", id="two-segments"),
    pytest.param("a/../b", id="up-in-the-middle"),
    pytest.param("~/x", id="home"),
    pytest.param("..\\..\\x", id="two-levels-up-with-backslashes"),
    pytest.param("c:\\x", id="drive"),
    pytest.param("-rf", id="leading-hyphen"),
    pytest.param("egfr-affinity\n", id="final-linefeed"),
]
"""Recipe names that break the pattern: by length, as paths, or at an end."""


def _read_named(vector_id: str, name: str) -> tuple[str, str] | None:
    """Read a vector's lock with `content.name` set to a name, both IDs recomputed.

    Args:
        vector_id: The vector whose lock is read.
        name: The recipe name to set.

    Returns:
        None when the lock is read; otherwise its condition and the member that
        the detail names.
    """
    lock = copy.deepcopy(VECTORS[vector_id]["input"]["lock"])
    lock["content"]["name"] = name
    try:
        read_lock(json.dumps(with_ids(lock)).encode())
    except LockV1Error as error:
        return error.code, error.detail.split(": ")[0]
    return None


@pytest.mark.parametrize("vector_id", _NAMED_LOCKS)
def test_a_recipe_name_in_a_lock_has_the_alphabet_of_its_pattern(
    vector_id: str,
) -> None:
    """Every ASCII character, and a few beyond it, first in a name and after a letter.

    `content.name` matches `^[a-z0-9][a-z0-9._-]{0,63}$`. A pattern's class
    holds exactly the ASCII characters it lists, and `$` does not match before a
    final linefeed. So an uppercase letter, a space, `/`, the backslash, a
    control character, a final linefeed, and every character outside ASCII
    break it, as do `.`, `_`, and `-` at the start. A lock whose recipe name
    breaks it is `lock.invalid_structure`, naming `content.name`; it is not
    `lock.unsafe_name`, whose filename rules cover the names of artifacts and of
    the retrieval manifest only. The rules are those of "The Lock Document:
    `content`", "Notation", and "Strict Reading" in the lock specification.
    """
    assert _read_named(vector_id, "egfr-affinity") is None
    found = {
        point: (
            _read_named(vector_id, f"{chr(point)}a"),
            _read_named(vector_id, f"a{chr(point)}"),
        )
        for point in [*range(128), *_OUTSIDE_ASCII, *_NAME_LOOKALIKES]
    }
    rejected = ("lock.invalid_structure", "content.name")
    assert found == {
        point: (
            None if chr(point) in _NAME_FIRST else rejected,
            None if chr(point) in _NAME_LATER else rejected,
        )
        for point in found
    }


@pytest.mark.parametrize("name", _RECIPE_NAMES_READ)
@pytest.mark.parametrize("vector_id", _NAMED_LOCKS)
def test_a_lock_may_hold_any_recipe_name_that_matches_its_pattern(
    vector_id: str, name: str
) -> None:
    """A name of 1 to 64 characters of the pattern is read, `a..b` among them.

    The pattern is that of "The Lock Document: `content`" in the lock
    specification.
    """
    assert _read_named(vector_id, name) is None


@pytest.mark.parametrize("name", _RECIPE_NAMES_REJECTED)
@pytest.mark.parametrize("vector_id", _NAMED_LOCKS)
def test_a_recipe_name_that_breaks_its_pattern_is_a_fault_of_the_structure(
    vector_id: str, name: str
) -> None:
    """An empty name, one of 65 characters or more, and a path are each rejected.

    The pattern admits no `/`, backslash, `~`, or `:`, and no name that starts
    with `.` or `-`, so neither `.`, `..`, nor a path is a recipe name. A lock
    that holds one is `lock.invalid_structure` in step 6 of strict reading,
    naming `content.name`. The rules are those of "The Lock Document:
    `content`" and "Strict Reading" in the lock specification.
    """
    assert _read_named(vector_id, name) == ("lock.invalid_structure", "content.name")


@pytest.mark.parametrize(
    "name", ["../../x", _ABSOLUTE], ids=["two-levels-up", "absolute"]
)
def test_the_verifier_rejects_a_lock_whose_recipe_name_is_a_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """A third party who verifies such a lock from its files gets exit status 2.

    Both IDs are recomputed and the records match, so only the name is at fault.
    The rule is that of "The Lock Document: `content`" in the lock specification.
    """
    lock = _edited_example(lambda lock: lock["content"].update(name=name))
    status, report = _run(_example_files(tmp_path, lock), capsys)
    # An accepted lock has a report with no error, which the comparison shows.
    found = (status, report.get("error"), report.get("detail", "").split(": ")[0])
    assert found == (INPUT_ERROR, "lock.invalid_structure", "content.name")


def test_a_lock_renamed_within_the_pattern_verifies_from_its_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A valid recipe name changes the snapshot ID and nothing that is verified."""
    lock = _edited_example(lambda lock: lock["content"].update(name="a..b"))
    status, report = _run(_example_files(tmp_path, lock), capsys)
    assert (status, report["ok"], report["mismatches"]) == (0, True, [])
    assert report["snapshot_id"] == lock["snapshot_id"] != EXAMPLE["sha256"]


class _CountedId(str):
    """An ID that counts how often any ID is compared with another for equality."""

    __slots__ = ()
    compared = 0

    @override
    def __eq__(self, other: object) -> bool:
        """Compare as a string, and count the comparison."""
        _CountedId.compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def _counted_ids(first: int, last: int) -> list[_CountedId]:
    """Give the IDs from `first` to `last`, sorted by bytes."""
    return sorted((_CountedId(i) for i in range(first, last + 1)), key=str.encode)


def test_a_reader_compares_each_id_a_bounded_number_of_times() -> None:
    """Looking one list of IDs up in another takes linear time, not quadratic.

    One selection holds about 490,000 assays, by the bioactivity rule of
    "Options of the Built-in Sources" in the lock specification. Each ID here
    is a separate object in each list, so a scan of a list would compare it with
    every ID of that list, and a set compares it with about one.
    """
    n = 3000
    lock = copy.deepcopy(VECTORS["lock-pubchem-parts"]["input"]["lock"])
    select = lock["content"]["sources"][0]["select"]
    compounds = _counted_ids(1, n)
    select["ids"] = compounds
    for missing in (select["missing"], select["options"]["headings"]["missing"]):
        missing[:] = [{"id": _CountedId(c), "reason": "not_found"} for c in compounds]
    assays = select["options"]["assays"]
    assays["entries"] = [
        {"aid": aid, "version": 1, "revision": 1} for aid in _counted_ids(1, n)
    ]
    assays["missing"] = [
        {"id": aid, "reason": "excluded_source"} for aid in _counted_ids(n + 1, 2 * n)
    ]
    _CountedId.compared = 0
    check_structure(lock)
    assert _CountedId.compared <= 5 * n


@pytest.mark.parametrize(
    ("parts", "code"),
    [
        ({"ids": ["2244"], "all_headings": "yes"}, "recipe.invalid_structure"),
        ({"headings": [{"heading": "LogP", "kind": "x"}]}, "recipe.invalid_structure"),
        ({"headings": [{"heading": 7}]}, "recipe.invalid_structure"),
        ({"assays": ["1000"], "assay_sources": ["ChEMBL"]}, "recipe.invalid_structure"),
        (
            {"assays": ["1000"], "assay_sources": {"include": "ChEMBL"}},
            "recipe.invalid_structure",
        ),
        (
            {"headings": [{"heading": "LogP", "heading_type": None}]},
            "recipe.invalid_structure",
        ),
        (
            {
                "headings": [
                    {"heading": "LogP", "labels": ["licenseref-provsnap-conflict"]}
                ]
            },
            "recipe.invalid_selection",
        ),
        (
            {
                "ids": ["2244"],
                "window": {"since": "2020-01-01", "before": "2019-01-01"},
            },
            "date.invalid_window",
        ),
    ],
    ids=[
        "flag-not-boolean",
        "unknown-entry-member",
        "heading-not-a-string",
        "source-filter-not-an-object",
        "source-list-not-a-list",
        "heading-type-null",
        "reserved-label-without-a-registry",
        "window-backward",
    ],
)
def test_a_pubchem_recipe_value_of_the_wrong_form_is_rejected(
    parts: dict[str, object], code: str
) -> None:
    """A `pubchem` selection is read against the recipe model first.

    A reserved label is rejected by itself, before any registry is asked.
    """
    with pytest.raises(LockV1Error) as caught:
        pubchem_selection(parts)
    assert caught.value.code == code


def test_what_only_a_caller_can_get_wrong_is_not_a_condition() -> None:
    """A label needs the run's registry, and a source filter its source table.

    Each answer from upstream needs its form. A window tests the named
    compounds alone, and never stands beside linked compounds.
    """
    nothing: dict[str, None] = {"exclude": None, "include": None}
    window = {"since": "2020-01-01", "before": None}
    calls: list[tuple[Callable[[], object], str]] = [
        (
            lambda: pubchem_selection(
                {"headings": [{"heading": "LogP", "labels": ["MIT"]}]}
            ),
            "a label is resolved against the registry of the run, and none is given",
        ),
        (
            lambda: pubchem_selection(
                {
                    "headings": [
                        {"heading": "LogP", "sources": {"include": ["DrugBank"]}}
                    ]
                }
            ),
            "a source is resolved through PubChem's source table, and none is given",
        ),
        (
            lambda: account_pubchem(
                PubChemRequest(["1"], window, ["1"], None, nothing), {}
            ),
            "a window does not stand beside linked compounds",
        ),
        (
            lambda: account_pubchem(
                PubChemRequest(None, None, ["1"], None, nothing),
                {"compounds": {"1": {"status": "after_pin"}}},
            ),
            "unknown upstream status 'after_pin'",
        ),
        (
            lambda: account_pubchem(
                PubChemRequest(None, window, None, ["1000"], nothing), {}
            ),
            "a window tests the named compounds, and none is named",
        ),
    ]
    for call, message in calls:
        with pytest.raises(ValueError, match=f"^{re.escape(message)}$") as caught:
            call()
        # A plain `ValueError`, and so no condition of the specification.
        assert type(caught.value) is ValueError


@pytest.mark.parametrize(
    ("source_column", "token"),
    [(["src_id"], "37"), ("src_id", 37.0)],
    ids=["column-not-a-string", "src-id-a-float"],
)
def test_a_query_source_filter_of_the_wrong_type_breaks_the_recipe_model(
    source_column: object, token: object
) -> None:
    """A source column is a string, and a `src_id` a string or an integer."""
    column = {"name": "src_id", "type": "int", "nullable": True, "hashed": True}
    with pytest.raises(LockV1Error) as caught:
        query_sources(source_column, {"exclude": [token]}, [column], ["37"])
    assert caught.value.code == "recipe.invalid_structure"


def test_an_assay_that_cannot_be_pinned_is_an_upstream_failure() -> None:
    """No lock is written for an assay that passes the filter and has no pin.

    That is no condition of "Error Conditions" in the lock specification. An
    assay that the source filter drops is never pinned, so it is listed.
    """
    nothing: dict[str, None] = {"exclude": None, "include": None}
    for revision in (None, 0, 2**53, True, "1"):
        answer = {"status": "returned", "dsn": "N", "version": 1, "revision": revision}
        request = PubChemRequest(None, None, None, ["1000"], nothing)
        message = "^assay 1000 is served with no version and revision to pin$"
        with pytest.raises(UpstreamError, match=message):
            account_pubchem(request, {"assays": {"1000": answer}})
        dropped = PubChemRequest(None, None, None, ["1000"], {"exclude": ["N"]})
        result = account_pubchem(dropped, {"assays": {"1000": answer}})
        assert result["assays"] == {
            "entries": [],
            "missing": [{"id": "1000", "reason": "excluded_source"}],
        }


_DIGEST = "sha256:" + "0" * 64
_NUMBER: Any = 5
"""A value of the wrong type, for arguments that a caller types wrongly."""


@pytest.mark.parametrize(
    ("arrow_type", "type_name"),
    [
        ("list<a: b: int32>", "list<int>"),
        ("list<x<y: string not null>", "list<string>"),
        ("list<: date32[day]>", "list<date32>"),
        (
            "list<v: dictionary<values=string, indices=int32, ordered=0>>",
            "list<string>",
        ),
    ],
    ids=["colon-space", "angle-bracket", "empty", "dictionary-item"],
)
def test_a_list_item_field_may_have_any_name(arrow_type: str, type_name: str) -> None:
    """The item field's name is ignored, ": " and "<" included."""
    assert type_of_arrow(arrow_type) == type_name


@pytest.mark.parametrize(
    "arrow_type",
    ["list<a: list<b: int32>>", "large_list<a: b: int32>", "list<a: b: float>"],
    ids=["list-of-lists", "large-list", "float32-item"],
)
def test_a_list_item_is_still_one_allowed_scalar(arrow_type: str) -> None:
    """A name with ": " in it cannot smuggle in another item type."""
    with pytest.raises(LockV1Error) as caught:
        type_of_arrow(arrow_type)
    assert caught.value.code == "schema.invalid_field"


@pytest.mark.parametrize(
    ("row", "column", "code"),
    [
        ({"_id": "demo.item:1", "_license": None}, "_license", "record.invalid_value"),
        ({"_id": "demo.item:1", "_license": 5}, "_license", "record.invalid_value"),
        (
            {"_id": "demo.item:1", "_record_sha256": None},
            "_record_sha256",
            "record.invalid_value",
        ),
        (
            {"_id": "demo.item:1", "_record_sha256": _DIGEST[:-1]},
            "_record_sha256",
            "record.invalid_value",
        ),
        (
            {"_id": None, "_license": "CC0-1.0"},
            "_license",
            "canonical.null_not_allowed",
        ),
        ({"_id": 7, "_license": "CC0-1.0"}, "_license", "canonical.type_mismatch"),
    ],
    ids=[
        "null-license",
        "number-license",
        "null-record-hash",
        "short-record-hash",
        "null-id",
        "number-id",
    ],
)
def test_an_index_row_holds_valid_values(
    row: dict[str, object], column: str, code: str
) -> None:
    """Each index value is checked before a root is built."""
    root = data_root if column == "_record_sha256" else license_root
    with pytest.raises(LockV1Error) as caught:
        root([row])
    assert caught.value.code == code


def test_an_integer_of_any_length_gets_its_condition() -> None:
    """No input reaches Python's limit on integer conversion."""
    huge = 7 * 10**5000
    for call, code in [
        (lambda: jcs(huge), "canonical.integer_out_of_domain"),
        (lambda: map_value("int", huge), "canonical.integer_out_of_domain"),
        (
            lambda: query_id("demo.pair", ["n"], {"n": huge}),
            "canonical.integer_out_of_domain",
        ),
        (
            lambda: check_schema(read_schema(b'{"fields": [' + b"7" * 5000 + b"]}")),
            "schema.invalid_field",
        ),
    ]:
        with pytest.raises(LockV1Error) as caught:
            call()
        assert caught.value.code == code
        assert "bits" in caught.value.detail or code == "schema.invalid_field"


@pytest.mark.parametrize("depth", [33, 100_000], ids=["one-too-deep", "far-too-deep"])
def test_every_json_text_nests_at_most_32_deep(depth: int) -> None:
    """Deep JSON is one condition, never a crash."""
    deep = "[" * depth + "]" * depth
    readers: list[Callable[[str], object]] = [
        payload_text,
        load_carrier,
        lambda text: read_schema(text.encode()),
    ]
    for read in readers:
        with pytest.raises(LockV1Error) as caught:
            read(deep)
        assert caught.value.code == "canonical.nesting_too_deep"
    with pytest.raises(LockV1Error) as caught:
        parse_lock_json(deep)
    assert caught.value.code == "lock.invalid_json"
    assert json_depth(json.loads("[" * 32 + "]" * 32)) == 32


@pytest.mark.parametrize(
    "text",
    [
        "[" * 1_000_000 + "]" * 1_000_000,
        "[" * 1_000_000,
        '{"a":' * 100_000,
        '{"a": [' * 50_000 + "1" + "]}" * 50_000,
    ],
    ids=["closed", "never-closed", "objects-never-closed", "mixed"],
)
def test_a_lock_text_of_any_depth_is_invalid_json(text: str) -> None:
    """Nesting far beyond the cap, closed or not, is one condition, never a crash."""
    with pytest.raises(LockV1Error) as caught:
        parse_lock_json(text)
    assert caught.value.code == "lock.invalid_json"


def _nested(levels: int, form: str) -> str:
    """JSON text nested `levels` deep: arrays, objects, or both in turn."""
    value: object = 1
    for level in range(levels):
        array = form == "arrays" or (form == "both" and level % 2 == 1)
        value = [value] if array else {"a": value}
    return json.dumps(value)


@pytest.mark.parametrize(
    ("text", "too_deep"),
    [
        *(
            (_nested(levels, form), levels > 32)
            for form in ("arrays", "objects", "both")
            for levels in (32, 33)
        ),
        ('["' + "[" * 40 + '"]', False),
        ('{"' + "{" * 40 + '": 1}', False),
        ('["\\"' + "[" * 40 + '"]', False),
        ('["\\u0022' + "[" * 40 + '"]', False),
        ('["\\\\", ' + _nested(32, "arrays") + "]", True),
        ('["\\\\\\"' + "[" * 40 + '"]', False),
        ('["' + "[" * 40, False),
        ('["' + "[" * 40 + "\\", False),
        ('"' + '\\"' * 10_000 + "[" * 40, False),
        ("[" + ("[" * 20 + "]" * 20 + ",") * 2 + "1]", False),
    ],
    ids=[
        *(
            f"{levels}-{form}"
            for form in ("arrays", "objects", "both")
            for levels in (32, 33)
        ),
        "in-a-string",
        "in-a-key",
        "after-an-escaped-quote",
        "after-a-quote-by-its-code",
        "after-an-escaped-backslash",
        "after-a-backslash-and-a-quote",
        "never-closed",
        "never-closed-final-backslash",
        "many-escaped-quotes-never-closed",
        "closed-brackets-count-down",
    ],
)
def test_the_depth_of_a_text_is_read_from_its_brackets(
    text: str, *, too_deep: bool
) -> None:
    """Brackets and braces outside strings count, and a closing one counts down.

    The scan passes 32 levels and stops at 33. A string ends at a quote that no
    escape takes, and one that is never closed runs to the end of the text. It
    gives the depth of the parsed value for every text here that is JSON.
    """
    assert text_nests_too_deep(text) is too_deep
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return
    assert (json_depth(value) > 32) is too_deep


@pytest.mark.parametrize("escape", ["\\n", "\\u00e9", '\\"'])
def test_the_depth_scan_holds_no_memory_for_the_escapes_of_a_string(
    escape: str,
) -> None:
    """A string of many escapes is scanned in memory that does not grow with it.

    A lockfile of 64 MiB may be one string of escapes, and its reading must end
    in its condition and not in a `MemoryError`.
    """
    text = '["' + escape * 200_000 + '"]'
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        assert not text_nests_too_deep(text)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if started:
            tracemalloc.stop()
    assert peak < 2**16, peak


@pytest.mark.parametrize("limit", [0, 640, sys.get_int_max_str_digits()])
def test_a_lock_number_is_tested_as_its_token(limit: int) -> None:
    """A number token is tested as text, and not by a value that a parser makes.

    So an exponent is rejected whatever its value, a sign whatever follows it,
    and an integer of any length for its size, and no setting of the
    interpreter's digit limit changes an outcome.
    """
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(limit)
    try:
        for token in ("1e400", "-1e400", "1" + "0" * 4999, "-1" + "0" * 4999):
            with pytest.raises(LockV1Error) as caught:
                parse_lock_json(f'{{"n": [0, {token}]}}')
            assert caught.value.code == "lock.invalid_json"
            assert len(caught.value.detail) < 80
        assert parse_lock_json('{"n": 9007199254740991}') == {"n": 2**53 - 1}
    finally:
        sys.set_int_max_str_digits(previous)


@pytest.mark.parametrize(
    ("encoding", "mark", "code"),
    [
        ("utf-32-le", b"\xff\xfe\x00\x00", "lock.invalid_encoding"),
        ("utf-32-be", b"\x00\x00\xfe\xff", "lock.invalid_encoding"),
        ("utf-32-le", b"", "lock.invalid_json"),
        ("utf-32-be", b"", "lock.invalid_json"),
    ],
    ids=["le-with-mark", "be-with-mark", "le", "be"],
)
def test_a_lockfile_in_utf_32_is_not_read(
    encoding: str, mark: bytes, code: str
) -> None:
    """A reader reads a lockfile as UTF-8, and detects no other encoding.

    Python's `json.loads` reads each of these files as the minimal lock when it is
    given the bytes. A byte-order mark is not UTF-8; without one, the text holds
    `U+0000`, which JSON does not allow there.
    """
    lock = VECTORS["lock-minimal-snapshot-id"]["input"]["lock"]
    text = json.dumps(lock, indent=2)
    read_lock(text.encode())
    data = mark + text.encode(encoding)
    assert json.loads(data) == lock
    with pytest.raises(LockV1Error) as caught:
        read_lock(data)
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (
            lambda: index_leaves(
                [{"_id": "no-colon", "_license": "CC0-1.0"}], "_license"
            ),
            "record.invalid_id",
        ),
        (
            lambda: index_leaves(
                [{"_id": "demo.item:1", "_record_sha256": _DIGEST.upper()}],
                "_record_sha256",
            ),
            "record.invalid_value",
        ),
        (
            lambda: index_leaves(
                [{"_id": "demo.item:1", "_license": "MIT OR Apache-2.0"}], "_license"
            ),
            "record.invalid_value",
        ),
        (lambda: gunzip(b"ATOM 1 N\n"), "artifact.gzip_invalid"),
        (lambda: query_id("Demo.pair", ["n"], {"n": 1}), "record.invalid_id"),
        (lambda: query_id("demo.pair", ["n", "n"], {"n": 1}), "record.invalid_id"),
        (lambda: query_id("demo.pair", ["n"], {}), "record.column_mismatch"),
        (
            lambda: query_id("demo.pair", ["name"], {"name": "\ud800"}),
            "canonical.invalid_unicode",
        ),
        (lambda: query_id("demo.pair", ["Z"], {"Z": 1}), "schema.invalid_name"),
        (lambda: query_id("demo.pair", ["_x"], {"_x": 1}), "schema.invalid_name"),
        (lambda: query_id("demo.pair", [_NUMBER], {_NUMBER: 1}), "schema.invalid_name"),
    ],
    ids=[
        "leaf-id-grammar",
        "leaf-digest-form",
        "leaf-license-id",
        "gzip-magic",
        "query-prefix-pattern",
        "query-key-repeat",
        "query-key-column-absent",
        "query-key-surrogate",
        "query-key-uppercase-name",
        "query-key-reserved-name",
        "query-key-number-name",
    ],
)
def test_public_helpers_are_as_strict_as_the_specification(
    call: Callable[[], object], code: str
) -> None:
    """A helper called directly rejects what the rule it cites rejects."""
    with pytest.raises(LockV1Error) as caught:
        call()
    assert caught.value.code == code


@pytest.mark.parametrize("value", ["MIT OR Apache-2.0", Number("5"), 5, None], ids=repr)
def test_a_carrier_license_is_one_license_id(value: object) -> None:
    """`_license` holds one license ID and nothing else."""
    schema = check_schema(VECTORS["schema-compounds"]["input"]["schema"])
    record = copy.deepcopy(VECTORS["rec-compound"]["input"]["record"])
    carrier_record(schema, record)
    record["_license"] = value
    with pytest.raises(LockV1Error) as caught:
        carrier_record(schema, record)
    assert caught.value.code == "record.invalid_value"


@pytest.mark.parametrize(
    ("field", "member", "value", "code"),
    [
        ("sequence_sha256", "digest_of", "", "schema.role_rule"),
        ("sequence_sha256", "molecule_type_column", "", "schema.role_rule"),
        ("sequence_sha256", "digest_of", "entry", "schema.role_rule"),
        ("sequence_sha256", "digest_of", 5, "schema.invalid_field"),
        ("_public_on", "bound", ["exact"], "schema.invalid_field"),
    ],
    ids=[
        "empty-digest-of",
        "empty-molecule-type-column",
        "digest-of-names-no-sequence",
        "number-digest-of",
        "array-bound",
    ],
)
def test_a_pointer_that_names_no_column_breaks_a_role_rule(
    field: str, member: str, value: object, code: str
) -> None:
    """A pointer that names no fitting column breaks a role rule.

    A pointer of the wrong JSON type, by contrast, is an invalid field.
    """
    schema = copy.deepcopy(VECTORS["schema-polymer-entities"]["input"]["schema"])
    next(f for f in schema["fields"] if f["name"] == field)[member] = value
    with pytest.raises(LockV1Error) as caught:
        check_schema(schema)
    assert caught.value.code == code


def test_a_taxon_list_has_no_repeats() -> None:
    """A `list<int>` taxon value is strictly ascending."""
    schema = check_schema(VECTORS["schema-polymer-entities"]["input"]["schema"])
    record = copy.deepcopy(VECTORS["rec-polymer-entity"]["input"]["record"])
    record_object(schema, record)
    record["taxon_ids"] = [9606, 9606]
    with pytest.raises(LockV1Error) as caught:
        record_object(schema, record)
    assert caught.value.code == "record.invalid_value"


def test_leaves_sort_by_bytes_not_by_case() -> None:
    """`demo.item:B` (0x42) sorts before `demo.item:a` (0x61)."""
    rows = [
        {"_id": "demo.item:a", "_license": "CC0-1.0"},
        {"_id": "demo.item:B", "_license": "CC0-1.0"},
    ]
    leaves = index_leaves(rows, "_license")
    assert [json.loads(leaf)[0] for leaf in leaves] == ["demo.item:B", "demo.item:a"]
    assert license_root(rows) == license_root(rows[::-1])


def test_a_query_id_follows_the_sorted_key_whatever_the_order_given() -> None:
    """The `_id` components follow the key in byte order."""
    row: dict[str, object] = {"n": -5, "name": "a/b c:\u00e9"}
    assert query_id("demo.pair", ["name", "n"], row) == query_id(
        "demo.pair", ["n", "name"], row
    )
    assert (
        query_id("demo.pair", ["name", "n"], row) == "demo.pair:-5/a%2Fb%20c%3A%C3%A9"
    )


@pytest.mark.parametrize(
    ("timestamp", "day"),
    [
        ("2021-09-30t23:30:00z", "2021-09-30"),
        ("2016-12-31T23:59:60Z", "2016-12-31"),
        ("2021-09-30T23:59:59.999-00:01", "2021-10-01"),
        ("2021-10-01T00:00:00-00:00", "2021-10-01"),
        ("0001-01-01T00:00:00Z", "0001-01-01"),
    ],
    ids=[
        "lowercase",
        "leap-second",
        "fraction-minute-offset",
        "minus-zero",
        "first-day",
    ],
)
def test_a_timestamp_with_a_time_zone_has_one_utc_date(
    timestamp: str, day: str
) -> None:
    """The UTC date is the date of the instant (RFC 3339)."""
    assert utc_day(timestamp) == day


@pytest.mark.parametrize(
    "timestamp",
    [
        "2021-09-30T24:00:00Z",
        "2021-02-29T00:00:00Z",
        "2021-09-30T23:30:00+24:00",
        "2021-09-30T23:30:00+05:60",
        "2021-09-30 23:30:00Z",
        "2021-09-30T23:30Z",
        "2021-09-30",
        _NUMBER,
    ],
    ids=[
        "hour-24",
        "february-29",
        "offset-hour-24",
        "offset-minute-60",
        "space-separator",
        "no-seconds",
        "date-only",
        "number",
    ],
)
def test_a_malformed_timestamp_is_an_invalid_date(timestamp: object) -> None:
    """A timestamp that names no real instant has no UTC date."""
    with pytest.raises(LockV1Error) as caught:
        utc_day(timestamp)
    assert caught.value.code == "date.invalid"


def test_only_the_day_after_the_calendar_is_written_10000_01_01() -> None:
    """The end of 9999-12-31 is shown, and no later day is."""
    assert interval_object(interval("9999-12-31", "day")) == [
        "9999-12-31",
        "10000-01-01",
    ]
    with pytest.raises(LockV1Error) as caught:
        interval_object((2932897, 2932898))
    assert caught.value.code == "canonical.date_out_of_range"
    with pytest.raises(LockV1Error) as caught:
        pass_shows("upper_bound", "2020-01-01", None)
    assert caught.value.code == "schema.invalid_field"


def _rule(
    rule_id: str, key: object, license_id: object = "CC0-1.0"
) -> dict[str, object]:
    """A registry rule with only the members that decide a license."""
    return {"id": rule_id, "key": key, "license": license_id}


@pytest.mark.parametrize(
    ("key_columns", "rules"),
    [
        (["a", "a"], []),
        (["a"], [_rule("r", {})]),
        (["a"], [_rule("r", {"a": "x", "b": "y"})]),
        (["a"], [_rule("r", {"a": 5})]),
        (["a"], [_rule("r", {"a": "x"}, "MIT OR Apache-2.0")]),
        (["a"], ["a rule"]),
        (["a"], [{"key": {"a": "x"}, "license": "MIT"}]),
    ],
    ids=[
        "repeated-column",
        "column-absent",
        "another-column",
        "number-value",
        "license-expression",
        "not-an-object",
        "no-id",
    ],
)
def test_a_rule_gives_one_value_for_each_key_column(
    key_columns: list[str], rules: list[Any]
) -> None:
    """A rule has an ID, a license ID, and a value per key column."""
    with pytest.raises(LockV1Error) as caught:
        load_rules(key_columns, rules)
    assert caught.value.code == "registry.invalid"


@pytest.mark.parametrize(
    ("key", "code"),
    [
        ({"b": "x"}, "record.column_mismatch"),
        ({"a": "x", "b": "y"}, "record.column_mismatch"),
        (["x"], "record.column_mismatch"),
        ({"a": ["x"]}, "canonical.type_mismatch"),
    ],
    ids=["other-column", "extra-column", "not-an-object", "list-value"],
)
def test_a_key_of_the_wrong_shape_has_a_record_condition(
    key: object, code: str
) -> None:
    """A key's faults are those of a record with the same faults."""
    rules, malformed = [_rule("r", {"a": "x"})], cast("list[Any]", [key])
    assert assign_license(["a"], rules, [{"a": " x "}]) == "CC0-1.0"
    with pytest.raises(LockV1Error) as caught:
        assign_license(["a"], rules, malformed)
    assert caught.value.code == code


def test_a_registry_holds_each_license_id_once_in_any_case() -> None:
    """IDs equal after ASCII lowercasing are one ID twice."""
    check_registry_license_ids(["CC-BY-4.0", "CC-BY-SA-4.0"])
    for ids in (["CC0-1.0", "CC0-1.0"], ["CC0-1.0", "MIT OR Apache-2.0"]):
        with pytest.raises(LockV1Error) as caught:
            check_registry_license_ids(ids)
        assert caught.value.code == "registry.invalid"
    facts = dict.fromkeys(
        ("redistribution", "commercial_use"), "allowed"
    ) | dict.fromkeys(("share_alike", "attribution"), "not_required")
    with pytest.raises(LockV1Error) as caught:
        verdict(["MIT"], {"MIT": facts, "mit": facts}, [])
    assert caught.value.code == "registry.invalid"
    assert is_reserved_license("LICENSEREF-PROVSNAP-CONFLICT")
    assert not is_reserved_license("LicenseRef-provsnap-unverified-2")


def test_a_stored_index_is_checked_row_by_row_and_against_its_lock() -> None:
    """Each row is valid, and the lock agrees in type and value."""
    row = {"_id": "demo.item:1", "_record_sha256": _DIGEST, "_license": "CC0-1.0"}
    with pytest.raises(LockV1Error) as caught:
        check_index([{**row, "_license": "MIT OR Apache-2.0"}], {})
    assert caught.value.code == "record.invalid_value"
    stated = {
        "records": 1,
        "root_sha256": data_root([row]),
        "license_root_sha256": license_root([row]),
    }
    assert check_index([row], stated) == stated
    for lock_record_set in ({**stated, "records": True}, {}):
        with pytest.raises(LockV1Error) as caught:
            check_index([row], lock_record_set)
        assert caught.value.code == "index.lock_mismatch"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('a = """x"""""\n', {"a": 'x""'}),
        ('a = """a\\"""b"""\n', {"a": 'a"""b'}),
        ('t = { a = "}, {", b = 1 }\n', {"t": {"a": "}, {", "b": 1}}),
        ("t = {}\nu = { }\n", {"t": {}, "u": {}}),
        ("'\\e' = 1\n", {"\\e": 1}),
        ("a = '''it's'''\n", {"a": "it's"}),
        ('# it\'s "\\e" {\na = 1\n', {"a": 1}),
        ('[t]\n"07:32" = 1\n', {"t": {"07:32": 1}}),
        ('a = """\\\\x41"""\n', {"a": "\\x41"}),
        ("a = [07:32:00, 1979-05-27 07:32:00.5-07:00]\n", None),
        ("a = [\n  { b = 1 }, # {\n]\n", {"a": [{"b": 1}]}),
        ("a = 1979-05-27 07:32Z\n", "recipe.invalid_structure"),
        ("a = [07:32:00, 08:00]\n", "recipe.invalid_structure"),
        ("t = { a = 1 ,\t}\n", "recipe.invalid_structure"),
        ("t = { a = 1 # c\n}\n", "recipe.invalid_structure"),
        ('"\\e" = 1\n', "recipe.invalid_structure"),
        ('a = "\\\\\\e"\n', "recipe.invalid_structure"),
        ('a = """\nx \\\n  \\xZZ"""\n', "recipe.invalid_structure"),
        ("t = { a = [1, 2], b = { c = 07:32 } }\n", "recipe.invalid_structure"),
        ("a = 1979-05-27T07:32-07:00\n", "recipe.invalid_structure"),
    ],
)
def test_toml_1_0_is_read_alike_on_every_interpreter(text: str, value: object) -> None:
    """A TOML 1.1.0 addition is found only outside comments and literal strings.

    Each case has one outcome under every interpreter: a value, or
    `recipe.invalid_structure`. `None` stands for a value that holds dates or
    times, which only their kinds describe.
    """
    if value == "recipe.invalid_structure":
        assert toml_1_0_fault(text) is not None
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == value
        return
    assert toml_1_0_fault(text) is None
    parsed = read_toml_1_0(text)
    assert parsed == tomllib.loads(text)
    if value is not None:
        assert parsed == value


_TOML_1_0_VALUES = [
    "1",
    '"text"',
    "'lit \\e \\x41 07:32 { , }'",
    '"\\\\e \\\\x41"',
    '"""a\n\\\\x41 \\\n  b"""',
    "[1, 2,]",
    "[\n  1,\n  2,\n]",
    "{ a = 1, b = [\n  2,\n] }",
    '{ q = """x\ny""" }',
    "'''\n\\e\n'''",
    "07:32:00",
    "1979-05-27T07:32:00Z",
    "1979-05-27 07:32:00.25-07:00",
    '"07:32"',
    "[07:32:00, 1979-05-27]",
]
_TOML_1_1_VALUES = [
    "{ a = 1, }",
    "{\n  a = 1\n}",
    '"\\e"',
    '"\\x41"',
    '"""\n\\x41"""',
    "07:32",
    "1979-05-27T07:32Z",
    "1979-05-27 07:32",
    "[07:32]",
    "{ t = 07:32 }",
]


@given(
    st.lists(
        st.tuples(
            st.sampled_from(_TOML_1_0_VALUES + _TOML_1_1_VALUES),
            st.sampled_from(["", " # { a = 1, } \\e \\x41 07:32 '\"", " # 07:32"]),
        ),
        min_size=1,
        max_size=6,
    )
)
def test_a_toml_document_is_rejected_exactly_when_it_uses_toml_1_1(
    lines: list[tuple[str, str]],
) -> None:
    """Documents mixed from TOML 1.0.0 and the four additions.

    Whether a document uses an addition is known by construction, so the test
    holds under an interpreter whose library reads TOML 1.0.0 and under one
    whose library reads TOML 1.1.0.
    """
    text = "".join(
        f"k{i} = {value}{comment}\n" for i, (value, comment) in enumerate(lines)
    )
    if any(value in _TOML_1_1_VALUES for value, _ in lines):
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"
    else:
        assert read_toml_1_0(text) == tomllib.loads(text)


@pytest.mark.parametrize(
    ("text", "accepted"),
    [
        ("x = [1e400]\n", False),
        ("x = { a = 99999999999999999999 }\n", False),
        ("x = [0, 9223372036854775808]\n", False),
        ("x = 1" + "1" * 30 + "z\n", False),
        ("x = '1e400'\n# 1e400 9223372036854775808\ny = 1\n", True),
        ("x = 1_000.5e3\n", True),
        ("x = 0b" + "0" * 100 + "1\n", True),
        ("x = [+inf, -nan, 1e-400]\n", True),
        ("[99999999999999999999]\n[[a.99999999999999999999]]\n", True),
        ("t = { a = 1, 99999999999999999999 = 2 }\n", True),
        ("x = 1979-05-27 07:32:00Z\n", True),
        ("[a.b]\n[[c]]\nx = " + "[" * 32 + "]" * 32 + "\n", True),
        ("x = [" + "{ a = [], b = 1 }, " * 40 + "]\n", True),
        ("x = [[[]], " + "[" * 32 + "]" * 32 + "]\n", False),
    ],
)
def test_the_limits_of_step_a_are_read_from_the_text(
    text: str, *, accepted: bool
) -> None:
    """Integers, floats, and nesting in values only.

    A key, a table header, a string, and a comment hold no number and no
    nesting that the limits count.
    """
    if accepted:
        assert toml_1_0_fault(text) is None
        assert jcs(toml_as_json(read_toml_1_0(text))) == jcs(
            toml_as_json(tomllib.loads(text))
        )
    else:
        assert toml_1_0_fault(text) is not None
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"


_INT64 = range(-(2**63), 2**63)
_OVERFLOW = Fraction(2**1024 - 2**970)
"""The least value whose nearest binary64 value is an infinity, a tie to even."""


@given(
    st.integers(-(2**64), 2**64)
    | st.sampled_from([-(2**63) - 1, -(2**63), 2**63 - 1, 2**63]),
    st.sampled_from(["d", "_", "x", "o", "b"]),
)
def test_an_integer_is_in_range_by_its_value_in_every_base(
    value: int, form: str
) -> None:
    """Accepted exactly when it is in the 64-bit range."""
    if form in "xob" and value < 0:
        form = "d"
    if form == "d":
        written = str(value)
    elif form == "_":
        written = f"{value:_}"
    else:
        written = f"0{form}{value:{form}}"
    text = f"n = {written}\n"
    if value in _INT64:
        assert read_toml_1_0(text) == {"n": value}
    else:
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"


@given(
    st.integers(1, 10**20),
    st.integers(285, 330),
    st.sampled_from(["", "-"]),
)
def test_a_float_is_rejected_exactly_when_it_rounds_to_an_infinity(
    digits: int, exponent: int, sign: str
) -> None:
    """The exact value decides, not the library."""
    written = f"{sign}{str(digits)[0]}.{str(digits)[1:] or '0'}e{exponent}"
    exact = Fraction(Decimal(written.lstrip("-")))
    text = f"x = {written}\n"
    if exact < _OVERFLOW:
        assert read_toml_1_0(text) == tomllib.loads(text)
    else:
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"


@given(
    st.lists(st.sampled_from(["[", "{ a = "]), min_size=1, max_size=40),
    st.sampled_from(["", "[t.u.v]\n", "[[t]]\n"]),
    st.sampled_from(
        ["x", "a.b.c.d.e.f.g.h.i.j.k.l.m.n.o.p.q.r.s.t.u.v.w.x.y.z.a.b.c.d.e.f"]
    ),
)
def test_values_nest_at_most_32_deep(opened: list[str], header: str, key: str) -> None:
    """Arrays and inline tables count; headers and dotted keys do not."""
    closing = "".join("]" if bracket == "[" else " }" for bracket in reversed(opened))
    text = f"{header}{key} = {''.join(opened)}1{closing}\n"
    if len(opened) <= 32:
        assert read_toml_1_0(text) == tomllib.loads(text)
    else:
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"


def test_only_lists_of_file_kinds_and_headings_may_be_empty() -> None:
    """An empty list states nothing for those two only."""
    assert stated_parts("chembl", {"queries": ["a"], "files": [], "headings": []}) == [
        "queries"
    ]
    for selection in ({"queries": []}, {"ids": ["6OAV"], "record_sets": []}):
        with pytest.raises(LockV1Error) as caught:
            stated_parts("rcsb" if "ids" in selection else "chembl", selection)
        assert caught.value.code == "recipe.invalid_selection"


@pytest.mark.parametrize("limit", [0, 640, sys.get_int_max_str_digits()])
def test_the_text_decides_the_range_of_an_integer(limit: int) -> None:
    """No setting of the interpreter's digit limit changes an outcome.

    The scan rejects a long integer by its text, before `tomllib` would
    convert it, so the library's bare `ValueError` at the limit is never met.
    """
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(limit)
    try:
        for digits in ("1" * 4301, "1" * 20, str(2**63), "1" + "_0" * 2000):
            text = f"x = {digits}\n"
            assert toml_1_0_fault(text) is not None
            with pytest.raises(LockV1Error) as caught:
                read_toml_1_0(text)
            assert caught.value.code == "recipe.invalid_structure"
        assert read_toml_1_0("x = -9_223_372_036_854_775_808\n") == {"x": -(2**63)}
        assert read_toml_1_0("x = 0x00007FFF_FFFF_FFFF_FFFF\n") == {"x": 2**63 - 1}
    finally:
        sys.set_int_max_str_digits(previous)


def test_nineteen_conditions_have_one_exit_code() -> None:
    """The fixed exit codes, and data conditions for every other code.

    The table of fixed codes is that of "Exit Codes" in the lock specification:
    sixteen conditions name a fault in input that is always the user's, and
    three an integrity failure.
    """
    inputs = ORIGINS[:3]
    fixed = {code for code in CODES if len({exit_code(code, o) for o in inputs}) == 1}
    assert len(CODES) == 42
    assert len(fixed) == 19
    assert {"recipe.too_large", "lock.unsafe_name"} <= fixed
    # What provsnap ships or builds itself is a defect for every condition.
    assert {exit_code(code, "provsnap") for code in CODES} == {1}
    assert Counter(exit_code(code, "user_input") for code in fixed) == {2: 16, 4: 3}
    data = CODES - fixed
    assert {"index.unsorted", "registry.invalid", "date.invalid"} <= data
    assert all(code.split(".")[0] not in {"recipe", "lock"} for code in data)


def test_two_ids_stand_for_two_contents_only_when_they_differ() -> None:
    """A pair is rejected only under one ID."""
    summary = VECTORS["pair-one-snapshot-id-other-root-rejected"]["input"]["summaries"]
    first, second = summary
    check_same_ids(first, first)
    check_same_ids(first, {**second, "snapshot_id": _DIGEST})
    reordered = {**first, "record_sets": first["record_sets"][::-1]}
    check_same_ids(first, reordered)
    assert check_id_file(b"6OAV\n") == "6OAV\n"


_RECIPE = b'name = "egfr-affinity"\nversion = "0.1.0"\n\n[[source]]\nid = "chembl"\n'


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (_RECIPE.replace(b'version = "0.1.0"\n', b""), "recipe.invalid_structure"),
        (_RECIPE.replace(b'"0.1.0"', b"1"), "recipe.invalid_structure"),
        (_RECIPE.replace(b"egfr", b"Egfr"), "recipe.invalid_name"),
        (b"a = " + b"[" * 100_000 + b"]" * 100_000, "recipe.invalid_structure"),
        (_RECIPE.replace(b"egfr", b"\xed\xa0\x80"), "canonical.invalid_unicode"),
        (b'name="a"\nversion="1"\nx=' + b"1" * 4301, "recipe.invalid_structure"),
    ],
    ids=[
        "version-absent",
        "version-a-number",
        "name-pattern",
        "deep",
        "surrogate",
        "4301-digits",
    ],
)
def test_a_recipe_file_is_read_before_its_name_is_checked(
    data: bytes, code: str
) -> None:
    """Bytes, then TOML, then the model, then the patterns."""
    assert read_recipe_file(_RECIPE) == {"name": "egfr-affinity", "version": "0.1.0"}
    with pytest.raises(LockV1Error) as caught:
        read_recipe_file(data)
    assert caught.value.code == code


def test_a_recipe_states_only_what_its_source_takes() -> None:
    """An adapter's own source fixes its own parts."""
    check_selection_parts("uniprot", ["ids", "anything"], ["rcsb", "uniprot"])
    check_selection_parts("chembl", ["window", "queries"])
    calls: list[tuple[Callable[[], object], str]] = [
        (
            lambda: check_selection_parts("chembl", ["queries", "record_sets"]),
            "recipe.invalid_selection",
        ),
        (lambda: check_selection_parts(_NUMBER, []), "recipe.invalid_structure"),
        (lambda: recipe_query_text("\ud800", None), "canonical.invalid_unicode"),
        (lambda: recipe_query_text(_NUMBER, None), "recipe.invalid_structure"),
        (lambda: query_names(["egfr", "Egfr"]), "recipe.invalid_selection"),
    ]
    for call, code in calls:
        with pytest.raises(LockV1Error) as caught:
            call()
        assert caught.value.code == code
    assert recipe_query_text(" \n", None) == " \n"


def _key(parts: list[str], spaced: str) -> str:
    """A dotted key of these parts, with these blanks around each dot."""
    return f"{spaced}.{spaced}".join(parts)


@given(
    st.lists(
        st.sampled_from(["a", "7", '"q.r"', "'s.t'", '"[x]"']), min_size=1, max_size=40
    ),
    st.sampled_from(["pair", "header", "array-header", "inline"]),
    st.sampled_from(["", " ", "\t"]),
)
def test_a_key_has_at_most_32_parts_wherever_it_stands(
    parts: list[str], place: str, spaced: str
) -> None:
    """A quoted key is one part; blanks around a dot change nothing."""
    key = _key(parts, spaced)
    text = {
        "pair": f"{key} = 1\n",
        "header": f"[{key}]\n",
        "array-header": f"[[{key}]]\n",
        "inline": f"t = {{ z = 1, {key} = 1 }}\n",
    }[place]
    if len(parts) <= 32:
        assert toml_1_0_fault(text) is None
        assert read_toml_1_0(text) == tomllib.loads(text)
    else:
        assert toml_1_0_fault(text) is not None
        with pytest.raises(LockV1Error) as caught:
            read_toml_1_0(text)
        assert caught.value.code == "recipe.invalid_structure"


_LIMIT_PROBE = """
import json, sys
sys.setrecursionlimit(int(sys.argv[1]))
sys.path.insert(0, sys.argv[2])
from oracle.lockv1 import LockV1Error, read_toml_1_0
key = ".".join(["k"] * 32)
deep = "[" * 31 + "]" * 31  # under an inline table at depth 1: 32 deep
texts = [
    f"[{key}]\\n{key} = {{ {key} = {deep} }}\\n",
    ".".join(["k"] * 33) + " = 1\\n",
    "[" + ".".join(["k"] * 1001) + "]\\n",
    "t = { " + ".".join(["k"] * 5001) + " = 1 }\\n",
]
outcomes = []
for text in texts:
    try:
        read_toml_1_0(text)
        outcomes.append("accepted")
    except LockV1Error as error:
        outcomes.append(error.code)
print(json.dumps(outcomes))
"""


@pytest.mark.parametrize("limit", [500, 5000])
def test_the_recursion_limit_at_import_changes_no_outcome(limit: int) -> None:
    """The cap of 32 parts comes before the library's own cap.

    The library caps the parts of a key at the recursion limit when it is
    imported, so the limit is set before the verifier, and so the library, is
    imported, in a fresh interpreter.
    """
    tests = str(VERIFIER_DIR.parent.parent)
    run = subprocess.run(  # noqa: S603 - the interpreter itself, with fixed arguments
        [sys.executable, "-I", "-c", _LIMIT_PROBE, str(limit), tests],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    structure = "recipe.invalid_structure"
    assert json.loads(run.stdout) == ["accepted", structure, structure, structure]


_STACK_PROBE = """
import json, sys, threading
from pathlib import Path
stack, limit, frames = (int(value) for value in sys.argv[1:4])
sys.path.insert(0, sys.argv[4])
from oracle.lockv1 import (
    LockV1Error, load_carrier, payload_text, read_lock, read_schema
)
readers = {
    "read_lock": read_lock,
    "payload_text": lambda data: payload_text(data.decode()),
    "read_schema": read_schema,
    "load_carrier": lambda data: load_carrier(data.decode()),
}
texts = {path.name: path.read_bytes() for path in Path(sys.argv[5]).iterdir()}
found = {}

def outcome(read, data, depth):
    if depth:
        return outcome(read, data, depth - 1)
    try:
        read(data)
    except LockV1Error as error:
        return error.code
    return "accepted"

def run():
    for reader, read in readers.items():
        for name, data in sorted(texts.items()):
            first, seen = outcome(read, data, 0), set()
            for depth in range(frames + 1):
                try:
                    seen.add(outcome(read, data, depth))
                except RecursionError:
                    seen.add("RecursionError")
            found[f"{reader} {name}"] = [first, sorted(seen)]

sys.setrecursionlimit(limit)
if stack:
    threading.stack_size(stack)
    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
else:
    run()
print(json.dumps(found))
"""


def _nested_lock(levels: int, *, arrays: bool) -> bytes:
    """A valid lock of an unknown source whose options nest `levels` deep.

    Its `options` stand at depth 6, so 26 more levels make 32. With `arrays`,
    arrays and objects alternate, as the general rules allow.
    """
    value: object = 1
    for level in range(levels - 6):
        value = [value] if arrays and level % 2 else {"a": value}
    lock = copy.deepcopy(VECTORS["lock-unknown-source"]["input"]["lock"])
    lock["content"]["sources"][0]["select"]["options"]["nested"] = value
    return json.dumps(with_ids(lock)).encode()


@pytest.mark.parametrize(
    ("stack", "limit", "frames"),
    [(256 * 2**10, 1000, 0), (0, 150, 150)],
    ids=["small-stack", "low-recursion-limit"],
)
def test_the_stack_and_the_recursion_limit_change_no_outcome(
    tmp_path: Path, stack: int, limit: int, frames: int
) -> None:
    """The depth of JSON text is read from the text before a parser nests.

    In a fresh interpreter, the four depth vectors, texts of 2,000 and 5,000
    levels, and a lock 33 deep are rejected, and valid locks 32 deep are read:
    in a thread with a stack of 256 KiB, and under a recursion limit of 150.
    That holds for a lockfile, `lock.invalid_json`, and for a payload, a carrier,
    and a schema description, `canonical.nesting_too_deep`. Called from deeper
    and deeper in the stack, a reader may run out of room, which is a
    `RecursionError` and no condition, but it never calls a valid text invalid.
    """
    depth = [
        f"read-depth-{levels}-{form}-rejected"
        for levels in (1000, 100_000)
        for form in ("arrays", "objects")
    ]
    for vector_id in depth:
        given = VECTORS[vector_id]["input"]
        data = (
            file_of_parts(given["lock_file_parts"])
            if "lock_file_parts" in given
            else given["lock_file_text"].encode()
        )
        (tmp_path / vector_id).write_bytes(data)
    texts = {
        "example": json.dumps(EXAMPLE["input"]["lock"]).encode(),
        "valid-32-objects": _nested_lock(32, arrays=False),
        "valid-32-arrays": _nested_lock(32, arrays=True),
        "deep-33-objects": _nested_lock(33, arrays=False),
        "deep-2000-arrays": ("[" * 2000 + "]" * 2000).encode(),
        "deep-5000-objects": ('{"a":' * 5000 + "1" + "}" * 5000).encode(),
    }
    for name, data in texts.items():
        (tmp_path / name).write_bytes(data)
    tests = str(VERIFIER_DIR.parent.parent)
    argv = [str(stack), str(limit), str(frames), tests, str(tmp_path)]
    run = subprocess.run(  # noqa: S603 - the interpreter itself, with fixed arguments
        [sys.executable, "-I", "-c", _STACK_PROBE, *argv],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    found = json.loads(run.stdout)
    invalid = {*depth, *(name for name in texts if name.startswith("deep-"))}
    codes = {
        "read_lock": "lock.invalid_json",
        "payload_text": "canonical.nesting_too_deep",
        "read_schema": "canonical.nesting_too_deep",
        "load_carrier": "canonical.nesting_too_deep",
    }
    assert {name: first for name, (first, _) in found.items()} == {
        f"{reader} {name}": code if name in invalid else "accepted"
        for reader, code in codes.items()
        for name in [*depth, *texts]
    }
    for name, (first, seen) in found.items():
        assert set(seen) <= {first, "RecursionError"}, name


def test_python_dash_m_runs_the_verifier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`python -m` on the package runs the command line and exits with its status."""
    monkeypatch.setattr(sys, "argv", ["lockv1", *_example_files(tmp_path)])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("oracle.lockv1", run_name="__main__", alter_sys=True)
    assert stopped.value.code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


@given(st.floats(allow_nan=False, allow_infinity=False))
def test_the_shortest_digits_agree_with_python(number: float) -> None:
    """Python's `repr` also writes the shortest digits that round back, nearest first.

    The verifier finds its digits by exact search, so agreement with an
    independent algorithm on arbitrary floats is evidence for both. Only the
    digits are compared: the layouts differ.
    """
    text = format_float(number)
    assert float(text) == number
    if number != 0:
        digits = Decimal(repr(abs(number))).normalize().as_tuple()
        expected = (
            "".join(map(str, digits.digits)),
            len(digits.digits) + int(digits.exponent),
        )
        assert shortest_digits(abs(number)) == expected


@pytest.mark.parametrize(
    ("bits", "text"),
    [
        ("7fefffffffffffff", "1.7976931348623157e+308"),
        ("0010000000000000", "2.2250738585072014e-308"),
        ("000fffffffffffff", "2.225073858507201e-308"),
        ("3eb0c6f7a0b5ed8d", "0.000001"),
        ("3e7ad7f29abcaf48", "1e-7"),
        ("444b1ae4d6e2ef50", "1e+21"),
        ("4415af1d78b58c40", "100000000000000000000"),
    ],
)
def test_float_layout_boundaries(bits: str, text: str) -> None:
    """The layout switches where "Numbers" in the lock specification says."""
    number = struct.unpack(">d", bytes.fromhex(bits))[0]
    assert format_float(number) == text
    assert format_float(-number) == "-" + text


def test_the_verifier_imports_only_the_standard_library() -> None:
    """Every import in the verifier is relative or names a standard-library module."""
    found = set()
    for path in VERIFIER_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module is not None
            ):
                found.add(node.module.split(".")[0])
    assert found, "no imports were found"
    assert found <= sys.stdlib_module_names, sorted(found - sys.stdlib_module_names)
