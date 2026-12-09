# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the lock document.

Covers "Top Level and General Rules", "`content`", "The Lock Document: Artifacts",
"The Derivation Record", and "`context`" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0010. It also covers the tiers and inputs of
the `pubchem` bioactivity record sets, from "Options of the Built-in Sources"
in the lock specification. And it covers the filename rules of
"The Lock Document: Artifacts", which are checked after every other rule of a
lock.
"""

import copy
import json
import string
from pathlib import Path
from typing import Any

import pytest
from exact_errors import raises_exactly
from lock_v1_vectors import changed_lock, load_vectors
from pydantic import ValidationError

from provsnap._core.errors import LockStructureError, UnsafeNameError
from provsnap._core.licensing import Licensing
from provsnap._core.lock import (
    LOCK_VERSION,
    SCHEMA_DIALECT,
    UNSAFE_NAME,
    Content,
    Lock,
    check_file_name,
    lock_json_schema,
    lock_json_schema_text,
    validate_content,
    validate_lock,
)
from provsnap._core.model import (
    NOT_FILE_NAMES,
    first_error_type,
    thaw_object,
    validation_message,
)
from provsnap._core.selection import (
    ChemblSource,
    OtherSource,
    PubchemSource,
    RcsbSource,
)

SCHEMA_FILE = Path(__file__).resolve().parents[3] / "docs/spec/lock-v1.schema.json"
"""The JSON Schema of a lock that the docs ship."""

BY_ID = {vector["id"]: vector for vector in load_vectors()}
EXAMPLE: dict[str, Any] = BY_ID["lock-snapshot-id"]["input"]["lock"]
MINIMAL: dict[str, Any] = BY_ID["lock-minimal-snapshot-id"]["input"]["lock"]
DERIVED: dict[str, Any] = BY_ID["lock-derived-window"]["input"]["lock"]


def _changed(lock: dict[str, Any], *changes: tuple[tuple[Any, ...], object]) -> Any:  # noqa: ANN401 - a JSON value
    value: Any = copy.deepcopy(lock)
    for path, new in changes:
        target = value
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = new
    return value


def _refused(value: Any, message: str) -> None:  # noqa: ANN401 - a JSON value
    with raises_exactly(LockStructureError, message):
        validate_lock(value)


def _unsafe(value: Any, message: str) -> None:  # noqa: ANN401 - a JSON value
    with raises_exactly(UnsafeNameError, f"lock: {message}"):
        validate_lock(value)


def test_the_lock_example_holds() -> None:
    """Every member of the example has its model."""
    lock = validate_lock(EXAMPLE)
    assert lock.lock_version == LOCK_VERSION == 1
    assert [type(source) for source in lock.content.sources] == [
        ChemblSource,
        PubchemSource,
        RcsbSource,
    ]
    assert lock.context.retrieval_manifest is not None
    assert type(lock.licensing) is Licensing
    assert lock.licensing.license_ids() == {
        "CC-BY-SA-3.0",
        "CC0-1.0",
        "LicenseRef-NCBI-public-domain",
    }


def test_the_minimal_lock_holds() -> None:
    """A derived lock with one parent and no record set."""
    lock = validate_lock(MINIMAL)
    assert lock.content.sources == ()
    assert lock.context.retrieval_manifest is None


def test_a_content_is_validated_alone() -> None:
    """A writer checks its `content` before it hashes it."""
    content = validate_content(EXAMPLE["content"])
    assert type(content) is Content
    with raises_exactly(LockStructureError, "content.name: Field required"):
        validate_content({k: v for k, v in EXAMPLE["content"].items() if k != "name"})
    with raises_exactly(
        LockStructureError,
        "content: Input should be a valid dictionary or instance of Content",
    ):
        validate_content([])


def test_a_lock_is_an_object() -> None:
    """The root of the location is the lock."""
    _refused([], "lock: Input should be a valid dictionary or instance of Lock")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ((("lock_version",), 2), "lock_version: Input should be 1"),
        ((("lock_version",), True), "lock_version: expected an integer, not bool"),
        (
            (("snapshot_id",), "sha256:" + "A" * 64),
            "snapshot_id: String should match pattern '^sha256:[0-9a-f]{64}$'",
        ),
        (
            (("licensing_id",), "0" * 64),
            "licensing_id: String should match pattern '^sha256:[0-9a-f]{64}$'",
        ),
        (
            (("licensing", "registry", "sha256"), 0.5),
            "licensing.registry.sha256: Input should be a valid string",
        ),
    ],
)
def test_the_top_level_has_its_members(
    change: tuple[tuple[Any, ...], object], message: str
) -> None:
    """The version, the two IDs, and the free-form `licensing`."""
    _refused(_changed(EXAMPLE, change), message)


def test_the_top_level_has_exactly_its_members() -> None:
    """An unknown member and an absent one are both refused."""
    _refused({**EXAMPLE, "signature": "x"}, "signature: Extra inputs are not permitted")
    lock = {key: value for key, value in EXAMPLE.items() if key != "licensing"}
    _refused(lock, "licensing: Field required")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            (("content", "name"), "EGFR"),
            "content.name: String should match pattern '^[a-z0-9][a-z0-9._-]{0,63}$'",
        ),
        (
            (("content", "version"), "0.1 beta"),
            (
                "content.version: String should match pattern"
                " '^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$'"
            ),
        ),
        (
            (("content", "parents"), ["sha256:" + "1" * 64, "sha256:" + "0" * 64]),
            "content.parents: the array is not sorted in byte order, or has a repeat",
        ),
    ],
)
def test_content_has_its_patterns_and_order(
    change: tuple[tuple[Any, ...], object], message: str
) -> None:
    """The name, the version, and sorted parents."""
    _refused(_changed(MINIMAL, change), message)


def test_a_lock_from_a_recipe_has_sources() -> None:
    """Sources are empty exactly when parents are not."""
    _refused(
        _changed(MINIMAL, (("content", "parents"), [])),
        "content: sources is empty exactly when parents is not",
    )
    sources = EXAMPLE["content"]["sources"]
    _refused(
        _changed(EXAMPLE, (("content", "parents"), ["sha256:" + "0" * 64])),
        "content: sources is empty exactly when parents is not",
    )
    assert sources


def test_a_lock_from_a_recipe_has_each_requested_record_set() -> None:
    """One entry for each requested record set, and no other."""
    record_sets = EXAMPLE["content"]["record_sets"]
    licensing = EXAMPLE["licensing"]["record_sets"]
    lock = _changed(
        EXAMPLE,
        (("content", "record_sets"), record_sets[:2]),
        (("licensing", "record_sets"), licensing[:2]),
    )
    _refused(
        lock,
        "content: record_sets has one entry for each record set that a selection"
        " requests: it lacks ['rcsb.entries', 'rcsb.files'] and has []",
    )
    extra = {**record_sets[2], "name": "rcsb.ligands"}
    lock = _changed(EXAMPLE, (("content", "record_sets"), [*record_sets, extra]))
    _refused(
        lock,
        "content: record_sets has one entry for each record set that a selection"
        " requests: it lacks [] and has ['rcsb.ligands']",
    )


def test_content_arrays_are_sorted_by_their_keys() -> None:
    """Sources by ID, artifacts by source then name, record sets by name."""
    sources = EXAMPLE["content"]["sources"]
    _refused(
        _changed(
            EXAMPLE, (("content", "sources"), [sources[1], sources[0], sources[2]])
        ),
        "content.sources: the array is not sorted by id, or has a repeat",
    )
    record_sets = EXAMPLE["content"]["record_sets"]
    _refused(
        _changed(EXAMPLE, (("content", "record_sets"), list(reversed(record_sets)))),
        "content.record_sets: the array is not sorted by name, or has a repeat",
    )
    artifact = EXAMPLE["content"]["artifacts"][0]
    after = {**artifact, "name": "chembl_38_sqlite.tar.gz"}
    _refused(
        _changed(EXAMPLE, (("content", "artifacts"), [after, artifact])),
        "content.artifacts: the array is not sorted by source, then name",
    )
    other = {**artifact, "source": "pubchem", "name": "a"}
    _refused(
        _changed(EXAMPLE, (("content", "artifacts"), [other, artifact])),
        "content.artifacts: the array is not sorted by source, then name",
    )


def test_two_artifacts_with_one_name_break_a_filename_rule_not_the_order() -> None:
    """The order lets equal keys stand; the filename rules refuse them."""
    artifact = EXAMPLE["content"]["artifacts"][0]
    _unsafe(
        _changed(EXAMPLE, (("content", "artifacts"), [artifact, artifact])),
        "content.artifacts[1].name: 'chembl_37_sqlite.tar.gz' and the name of"
        " content.artifacts[0], 'chembl_37_sqlite.tar.gz', are one name of the"
        " source chembl after ASCII lowercasing",
    )


def test_rcsb_files_describes_its_files() -> None:
    """In a lock from a recipe, `rcsb.files` has observed inputs."""
    reference = {"kind": "artifact", "digest": EXAMPLE["content"]["artifacts"][0]}
    reference["digest"] = EXAMPLE["content"]["artifacts"][0]["content_sha256"]
    lock = _changed(
        EXAMPLE,
        (("content", "record_sets", 3, "inputs"), "listed"),
        (("content", "record_sets", 3, "derived_from"), [reference]),
    )
    _refused(
        lock,
        "content: record_sets: rcsb.files describes its files, so its inputs are"
        " observed and it lists none",
    )


def test_a_query_record_set_has_the_schema_of_its_query() -> None:
    """The schema hash follows from the query's declared columns."""
    lock = _changed(
        EXAMPLE, (("content", "record_sets", 0, "schema_sha256"), "sha256:" + "0" * 64)
    )
    _refused(
        lock,
        "content: record_sets: the schema_sha256 of chembl.egfr_activities is not"
        " the hash of the description that its query declares",
    )


def test_an_artifact_belongs_to_a_source_of_the_lock() -> None:
    """Its source is one of the lock's sources."""
    lock = _changed(EXAMPLE, (("content", "artifacts", 0, "source"), "bindingdb"))
    _refused(lock, "content: artifacts: bindingdb is not a source of this lock")


def test_every_artifact_reference_is_listed() -> None:
    """A record set reads only artifacts that the lock lists."""
    lock = _changed(EXAMPLE, (("content", "artifacts"), []))
    digest = EXAMPLE["content"]["artifacts"][0]["content_sha256"]
    _refused(
        lock,
        f"content: record_sets: chembl.egfr_activities reads the artifact {digest},"
        " which content.artifacts does not list",
    )


def test_every_listed_artifact_is_read() -> None:
    """A described file, or any artifact no record set reads, is not listed."""
    extra = {"source": "rcsb", "name": "x.cif", "content_sha256": "sha256:" + "1" * 64}
    artifacts = [*EXAMPLE["content"]["artifacts"], extra]
    lock = _changed(EXAMPLE, (("content", "artifacts"), artifacts))
    _refused(lock, f"content: artifacts: no record set reads {extra['content_sha256']}")


FILE_NAMES = [
    "chembl_37_sqlite.tar.gz",
    "a" * 255,
    ".hidden",
    "...",
    "-rf",
    "~",
    "CON",
    "a.",
    "!#$%&'()*+,-.:;<=>?@[]^_`{|}~",
]
"""Names that are filenames: a leading full stop, three full stops, and names
that some platforms cannot hold, which the filename rules do not name."""

NOT_A_FILE_NAME = (
    "is not a filename, which is 1 to 255 printable ASCII characters with no"
    " space, /, or backslash"
)

OUTSIDE_THE_FORM = [
    ("dir/file", "'dir/file'"),
    ("dir\\file", "'dir\\\\file'"),
    ("a file", "'a file'"),
    ("", "''"),
    ("a\x00b", "'a\\x00b'"),
    ("a\n", "'a\\n'"),
    ("\ta", "'\\ta'"),
    ("a\x7f", "'a\\x7f'"),
    ("\xe9", "'\xe9'"),
    ("../../x", "'../../x'"),
    ("/tmp/x", "'/tmp/x'"),  # noqa: S108 - a name under test, never opened
    ("a" * 39 + " ", "'" + "a" * 39 + " '"),
    ("a" * 40 + " ", "'" + "a" * 40 + "'... (41 characters)"),
    ("a" * 256, "'" + "a" * 40 + "'... (256 characters)"),
]
"""Strings outside the form of a filename, each as a message quotes it: a long
one is cut after 40 characters, and its length is given."""


@pytest.mark.parametrize("name", FILE_NAMES)
def test_an_artifact_name_that_is_a_filename_is_read(name: str) -> None:
    """A leading full stop, `...`, and 255 characters are filenames."""
    lock = _changed(EXAMPLE, (("content", "artifacts", 0, "name"), name))
    assert validate_lock(lock).content.artifacts[0].name == name


@pytest.mark.parametrize(("name", "shown"), OUTSIDE_THE_FORM)
def test_an_artifact_name_outside_the_form_is_unsafe(name: str, shown: str) -> None:
    """No directory, host, query, space, control, or character outside ASCII."""
    lock = _changed(EXAMPLE, (("content", "artifacts", 0, "name"), name))
    _unsafe(lock, f"content.artifacts[0].name: {shown} {NOT_A_FILE_NAME}")


@pytest.mark.parametrize("name", NOT_FILE_NAMES)
def test_an_artifact_named_dot_or_dot_dot_is_unsafe(name: str) -> None:
    """Both have the form of a filename, and both name a directory."""
    lock = _changed(EXAMPLE, (("content", "artifacts", 0, "name"), name))
    _unsafe(
        lock,
        f"content.artifacts[0].name: {name!r} names a directory and is not a filename",
    )


def test_the_names_that_are_no_filenames_are_dot_and_dot_dot() -> None:
    """The rule names exactly these two."""
    assert NOT_FILE_NAMES == (".", "..")
    assert UNSAFE_NAME == UnsafeNameError.code == "lock.unsafe_name"


@pytest.mark.parametrize(
    ("name", "shown"), [*OUTSIDE_THE_FORM, (".", None), ("..", None)]
)
def test_the_retrieval_manifest_name_is_a_filename(
    name: str, shown: str | None
) -> None:
    """The manifest's name has the filename rules alone, and no other rule."""
    lock = _changed(EXAMPLE, (("context", "retrieval_manifest", "name"), name))
    where = "context.retrieval_manifest.name"
    if shown is None:
        _unsafe(lock, f"{where}: {name!r} names a directory and is not a filename")
    else:
        _unsafe(lock, f"{where}: {shown} {NOT_A_FILE_NAME}")


@pytest.mark.parametrize("name", FILE_NAMES)
def test_a_retrieval_manifest_name_that_is_a_filename_is_read(name: str) -> None:
    """The same filenames as for an artifact."""
    lock = _changed(EXAMPLE, (("context", "retrieval_manifest", "name"), name))
    manifest = validate_lock(lock).context.retrieval_manifest
    assert manifest is not None
    assert manifest.name == name


@pytest.mark.parametrize(
    ("path", "where"),
    [
        (("content", "artifacts", 0, "name"), "content.artifacts[0].name"),
        (("context", "retrieval_manifest", "name"), "context.retrieval_manifest.name"),
    ],
)
@pytest.mark.parametrize("value", [37, None, ["a"]])
def test_a_name_that_is_not_a_string_breaks_the_structure(
    path: tuple[str | int, ...], where: str, value: object
) -> None:
    """The filename rules are about strings."""
    _refused(
        _changed(EXAMPLE, (path, value)), f"{where}: Input should be a valid string"
    )


CHARACTERS = [
    *(chr(code) for code in range(128)),
    "\x80",
    "\xa0",
    "\xe9",
    "\u2028",
    "\ud800",
    "\ufeff",
    "\U0001f600",
]
"""Every ASCII character, and some outside ASCII: a control character, a
no-break space, a letter, a line separator, a lone surrogate, a byte-order
mark, and a character outside the Basic Multilingual Plane."""

IN_A_FILENAME = {chr(code) for code in range(0x21, 0x7F)} - {"/", "\\"}
"""The characters of a filename: printable ASCII but the slash and the backslash."""

NAME_PLACES = [
    (("content", "artifacts", 0, "name"), "content.artifacts[0].name"),
    (("context", "retrieval_manifest", "name"), "context.retrieval_manifest.name"),
]
"""The two names that the filename rules govern, with the place a message gives."""


@pytest.mark.parametrize(("path", "where"), NAME_PLACES, ids=["artifact", "manifest"])
@pytest.mark.parametrize("template", ["#", "a#b"], ids=["alone", "inside"])
@pytest.mark.parametrize(
    "character", CHARACTERS, ids=[f"U+{ord(c):04X}" for c in CHARACTERS]
)
def test_the_alphabet_of_a_filename(
    path: tuple[str | int, ...], where: str, template: str, character: str
) -> None:
    """Printable ASCII but `/` and the backslash, alone or among other characters."""
    name = template.replace("#", character)
    lock = _changed(EXAMPLE, (path, name))
    if name == ".":
        _unsafe(lock, f"{where}: '.' names a directory and is not a filename")
    elif character in IN_A_FILENAME:
        validate_lock(lock)
    else:
        _unsafe(lock, f"{where}: {name!r} {NOT_A_FILE_NAME}")


def test_the_alphabet_of_a_filename_is_that_of_its_definition() -> None:
    """94 printable characters, less the two separators of directories."""
    assert len(IN_A_FILENAME) == 92
    assert {".", "-", "_", "~", ":", "*", "?", "<", ">", "|", '"'} <= IN_A_FILENAME


@pytest.mark.parametrize("where", [where for _, where in NAME_PLACES])
def test_a_filename_has_1_to_255_characters(where: str) -> None:
    """255 characters are a filename; 256 and none are not."""
    check_file_name("x", where)
    check_file_name("x" * 255, where)
    with raises_exactly(
        UnsafeNameError,
        f"{where}: 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'..."
        f" (256 characters) {NOT_A_FILE_NAME}",
    ):
        check_file_name("x" * 256, where)
    with raises_exactly(UnsafeNameError, f"{where}: '' {NOT_A_FILE_NAME}"):
        check_file_name("", where)


def test_check_file_name_names_the_place() -> None:
    """The location is the caller's."""
    check_file_name("x.gz", "here")
    with raises_exactly(
        UnsafeNameError, "here: '..' names a directory and is not a filename"
    ):
        check_file_name("..", "here")


def _vector_lock(vector_id: str) -> Any:  # noqa: ANN401 - a JSON value
    inputs = BY_ID[vector_id]["input"]
    return changed_lock(
        BY_ID[inputs["base_vector"]]["input"]["lock"], inputs["changes"]
    )


def test_two_names_of_one_source_that_differ_only_in_case_are_unsafe() -> None:
    """They are one file on a filesystem that ignores letter case."""
    _unsafe(
        _vector_lock("read-artifact-names-differ-only-in-case-rejected"),
        "content.artifacts[1].name: 'chembl_37_sqlite.tar.gz' and the name of"
        " content.artifacts[0], 'chembl_37_sqlite.TAR.GZ', are one name of the"
        " source chembl after ASCII lowercasing",
    )


def test_two_names_that_differ_only_in_case_need_not_stand_side_by_side() -> None:
    """`c.ZIP` sorts between `c.TAR.GZ` and `c.tar.gz`."""
    lock = _vector_lock("read-artifact-names-differ-only-in-case-not-adjacent-rejected")
    assert [a["name"] for a in lock["content"]["artifacts"]] == [
        "c.TAR.GZ",
        "c.ZIP",
        "c.tar.gz",
    ]
    _unsafe(
        lock,
        "content.artifacts[2].name: 'c.tar.gz' and the name of content.artifacts[0],"
        " 'c.TAR.GZ', are one name of the source chembl after ASCII lowercasing",
    )
    lock["content"]["artifacts"][2]["name"] = "c.tar.bz2"
    validate_lock(lock)


def test_names_that_differ_only_in_case_may_belong_to_two_sources() -> None:
    """The rule is per source."""
    lock = _vector_lock("lock-filename-case-in-two-sources")
    names = [(a["source"], a["name"]) for a in lock["content"]["artifacts"]]
    assert names == [("chembl", "release.tar.gz"), ("pubchem", "RELEASE.tar.gz")]
    validate_lock(lock)


@pytest.mark.parametrize(("first", "second"), [("@", "`"), ("[", "{"), ("^", "~")])
def test_only_the_letters_a_to_z_are_folded(first: str, second: str) -> None:
    """ASCII lowercasing maps `A` to `Z` and changes nothing else.

    Each pair differs by the bit that tells an ASCII letter's case, and neither
    is a letter, so the two names are two files on any filesystem.
    """
    lock = _vector_lock("read-artifact-names-differ-only-in-case-rejected")
    lock["content"]["artifacts"][0]["name"] = f"a{first}"
    lock["content"]["artifacts"][1]["name"] = f"a{second}"
    assert validate_lock(lock).content.artifacts[1].name == f"a{second}"


@pytest.mark.parametrize("letter", string.ascii_uppercase)
def test_every_ascii_letter_is_folded(letter: str) -> None:
    """Each of `A` to `Z` is one name with its lowercase letter."""
    lock = _vector_lock("read-artifact-names-differ-only-in-case-rejected")
    lock["content"]["artifacts"][0]["name"] = f"a{letter}"
    lock["content"]["artifacts"][1]["name"] = f"a{letter.lower()}"
    _unsafe(
        lock,
        f"content.artifacts[1].name: 'a{letter.lower()}' and the name of"
        f" content.artifacts[0], 'a{letter}', are one name of the source chembl"
        " after ASCII lowercasing",
    )


def test_a_filename_rule_is_checked_after_every_other_rule() -> None:
    """A bad name with another fault of the structure is that fault."""
    _refused(
        _vector_lock("read-unsafe-name-and-unknown-tier-rejected"),
        "content.record_sets[2].tier: Input should be 'exact', 'membership', 'dated'"
        " or 'forward'",
    )
    lock = _changed(
        EXAMPLE,
        (("content", "artifacts", 0, "name"), ".."),
        (
            ("licensing", "record_sets", 1, "licenses"),
            {"LicenseRef-NCBI-public-domain": 2},
        ),
    )
    _refused(
        lock,
        "lock: licensing.record_sets[pubchem.compounds].licenses: counts must sum to"
        " the record count",
    )
    lock = _changed(
        EXAMPLE,
        (("context", "retrieval_manifest", "name"), ".."),
        (("content", "artifacts"), []),
    )
    digest = EXAMPLE["content"]["artifacts"][0]["content_sha256"]
    _refused(
        lock,
        f"content: record_sets: chembl.egfr_activities reads the artifact {digest},"
        " which content.artifacts does not list",
    )
    lock = _changed(
        EXAMPLE,
        (("context", "retrieval_manifest", "name"), ".."),
        (("context", "tool", "version"), "0.1.0 beta"),
    )
    _refused(
        lock,
        "context.tool.version: String should match pattern '^[\\x21-\\x7e]{1,255}$'",
    )


def test_a_content_checks_the_names_of_its_artifacts_last() -> None:
    """A writer's `content` has the filename rules of `validate_lock`."""
    content = _changed(EXAMPLE["content"], (("artifacts", 0, "name"), ".."))
    with raises_exactly(
        UnsafeNameError,
        "content.artifacts[0].name: '..' names a directory and is not a filename",
    ):
        validate_content(content)
    content["name"] = "Not A Name"
    with raises_exactly(
        LockStructureError,
        "content.name: String should match pattern '^[a-z0-9][a-z0-9._-]{0,63}$'",
    ):
        validate_content(content)


def test_a_copy_of_a_lock_keeps_the_filename_rules() -> None:
    """`model_copy` validates the copy as a new lock, the filename rules last."""
    lock = validate_lock(EXAMPLE)
    manifest = lock.context.retrieval_manifest
    assert manifest is not None
    context = lock.context.model_copy(
        update={"retrieval_manifest": manifest.model_copy(update={"name": ".."})}
    )
    with pytest.raises(ValidationError) as caught:
        lock.model_copy(update={"context": context})
    assert validation_message(caught.value, "lock") == (
        "lock: context.retrieval_manifest.name: '..' names a directory and is not a"
        " filename"
    )
    assert first_error_type(caught.value) == UNSAFE_NAME


def test_a_derived_lock_holds() -> None:
    """One parent, no sources, no artifacts, and listed record-set inputs."""
    lock = validate_lock(DERIVED)
    assert len(lock.content.parents) == 1
    assert lock.content.artifacts == ()


def test_a_derived_lock_lists_no_artifacts() -> None:
    """A derived lock cannot pin a file of its own."""
    artifact = {"source": "x", "name": "x", "content_sha256": "sha256:" + "1" * 64}
    lock = _changed(DERIVED, (("content", "artifacts"), [artifact]))
    _refused(lock, "content: artifacts is empty in a derived lock")


def test_a_derived_record_set_reads_a_record_set() -> None:
    """Each record set of a derived lock lists a record-set input."""
    transform = {
        "id": "demo.derive",
        "version": 1,
        "params": {},
        "seed": None,
        "tools": [],
    }
    record_set = {
        **DERIVED["content"]["record_sets"][1],
        "transform": transform,
        "excluded": None,
        "derived_from": [{"kind": "license_map", "digest": "sha256:" + "2" * 64}],
    }
    lock = _changed(MINIMAL, (("content", "record_sets"), [record_set]))
    _refused(
        lock,
        "content: record_sets: pubchem.compounds of a derived lock has a listed"
        " input of the kind record_set",
    )
    record_set["inputs"] = "observed"
    record_set["derived_from"] = []
    lock = _changed(MINIMAL, (("content", "record_sets"), [record_set]))
    _refused(
        lock,
        "content: record_sets: pubchem.compounds of a derived lock has a listed"
        " input of the kind record_set",
    )


DERIVATION_RULE = (
    "content: a lock derived by a provsnap transform has one parent and the same"
    " transform for every record set"
)


def test_a_provsnap_derivation_has_one_parent() -> None:
    """Two parents need a transform whose specification allows them."""
    parents = ["sha256:" + "0" * 64, "sha256:" + "1" * 64]
    _refused(_changed(DERIVED, (("content", "parents"), parents)), DERIVATION_RULE)


def test_a_provsnap_derivation_has_one_transform() -> None:
    """Every record set of the lock has the same transform object."""
    lock = _changed(
        DERIVED,
        (("content", "record_sets", 2, "transform", "params", "before"), "2019-08-01"),
    )
    _refused(lock, DERIVATION_RULE)


def test_another_transform_may_have_several_parents() -> None:
    """The rule binds version 1 of the two derivations only."""
    lock: Any = copy.deepcopy(DERIVED)
    lock["content"]["parents"] = ["sha256:" + "0" * 64, "sha256:" + "1" * 64]
    for record_set in lock["content"]["record_sets"]:
        record_set["transform"] = {**record_set["transform"], "version": 2}
    assert len(validate_lock(lock).content.parents) == 2


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            (("context", "created_at"), "2026-11-28T03:14:15+00:00"),
            (
                "context.created_at: String should match pattern"
                " '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'"
            ),
        ),
        (
            (("context", "tool", "version"), "0.1.0 beta"),
            (
                "context.tool.version: String should match pattern"
                " '^[\\x21-\\x7e]{1,255}$'"
            ),
        ),
        (
            (("context", "environment", "sqlite"), ""),
            (
                "context.environment.sqlite: String should match pattern"
                " '^[\\x21-\\x7e]{1,255}$'"
            ),
        ),
        (
            (("context", "retrieval_manifest", "rows"), -1),
            (
                "context.retrieval_manifest.rows: Input should be greater than or equal"
                " to 0"
            ),
        ),
        (
            (("context", "retrievals", 0, "upstream_state"), ""),
            (
                "context.retrievals[0].upstream_state: String should match pattern"
                " '^[\\x20-\\x7e]{1,255}$'"
            ),
        ),
        (
            (("context", "retrievals", 0, "finished_at"), "2026-11-28T03:60:00Z"),
            (
                "context.retrievals[0].finished_at: 2026-11-28T03:60:00Z names no real"
                " date and time"
            ),
        ),
        (
            (("context", "adapters", 0, "id"), "pubchem"),
            "context.adapters: the array is not sorted by id, or has a repeat",
        ),
        (
            (("context", "retrievals", 2, "source"), "chembl"),
            "context.retrievals: the array is not sorted by source, or has a repeat",
        ),
    ],
)
def test_context_has_its_members(
    change: tuple[tuple[Any, ...], object], message: str
) -> None:
    """Timestamps, printable tokens, and sorted arrays."""
    _refused(_changed(EXAMPLE, change), message)


def test_an_upstream_state_may_hold_spaces() -> None:
    """A state marker is printable ASCII, spaces included, or null."""
    marker = "2026-11-25 00:00:00 UTC"
    lock = validate_lock(
        _changed(EXAMPLE, (("context", "retrievals", 0, "upstream_state"), marker))
    )
    assert lock.context.retrievals[0].upstream_state == marker


def test_an_unknown_source_is_checked_by_the_general_rules_only() -> None:
    """Its options may hold anything the general rules allow."""
    lock = validate_lock(BY_ID["lock-unknown-source"]["input"]["lock"])
    (source,) = lock.content.sources
    assert type(source) is OtherSource
    assert thaw_object(source.select.options) == {
        "fields": ["accession", "sequence"],
        "reviewed_only": True,
        "shards": [1, 3],
    }


def test_the_shipped_json_schema_has_not_drifted() -> None:
    """The file in the docs is exactly what the models generate.

    Regenerate it with this command:

    ```sh
    pixi run python -c 'import sys, provsnap._core.lock as lock
    sys.stdout.write(lock.lock_json_schema_text())' > docs/spec/lock-v1.schema.json
    ```
    """
    assert SCHEMA_FILE.read_text(encoding="ascii") == lock_json_schema_text()


def test_the_json_schema_describes_a_lock() -> None:
    """It names its dialect and the six members of the top level."""
    schema = lock_json_schema()
    assert schema["$schema"] == SCHEMA_DIALECT
    assert SCHEMA_DIALECT == "https://json-schema.org/draft/2020-12/schema"
    assert schema["title"] == "Lock"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(EXAMPLE)
    assert json.loads(lock_json_schema_text()) == schema
    assert lock_json_schema_text().endswith("}\n")
    assert lock_json_schema_text().isascii()


def test_every_model_is_closed_in_the_json_schema() -> None:
    """No object of a lock takes a member that its model does not declare."""
    for name, definition in lock_json_schema()["$defs"].items():
        if definition.get("type") == "object" and name != "JsonValue":
            assert definition["additionalProperties"] is False, name


def test_a_lock_is_a_model() -> None:
    """The model's name is the schema's title."""
    assert Lock.__name__ == "Lock"


def test_a_provsnap_derivation_of_one_record_set() -> None:
    """One record set has one transform, which is the same as itself."""
    lock = _changed(
        DERIVED,
        (("content", "record_sets"), DERIVED["content"]["record_sets"][1:2]),
        (("licensing", "record_sets"), DERIVED["licensing"]["record_sets"][1:2]),
    )
    assert len(validate_lock(lock).content.record_sets) == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            (
                ("licensing", "record_sets", 2, "licenses"),
                {"CC-BY-4.0": 0, "CC0-1.0": 2},
            ),
            (
                "licensing.record_sets[2].licenses: the count of CC-BY-4.0 is 0,"
                " not 1 to 2^53 - 1"
            ),
        ),
        (
            (("licensing", "verdict", "verdict"), "ok"),
            (
                "licensing.verdict: verdict is ok, but its reason codes give"
                " ok-with-obligations"
            ),
        ),
        (
            (
                ("licensing", "record_sets", 1, "licenses"),
                {"LicenseRef-NCBI-public-domain": 2},
            ),
            (
                "lock: licensing.record_sets[pubchem.compounds].licenses: counts"
                " must sum to the record count"
            ),
        ),
    ],
)
def test_licensing_is_checked_by_its_own_rules_and_against_content(
    change: tuple[tuple[Any, ...], object], message: str
) -> None:
    """The section's own messages name the member at fault."""
    _refused(_changed(EXAMPLE, change), message)


_ARTIFACT = EXAMPLE["content"]["record_sets"][0]["derived_from"][0]
_PUBCHEM_ROOT = EXAMPLE["content"]["record_sets"][1]["root_sha256"]
_CHEMBL_ROOT = EXAMPLE["content"]["record_sets"][0]["root_sha256"]
_INPUTS = ("content", "record_sets", 0, "derived_from")
_NOT_ANOTHER = (
    "content: record_sets: chembl.egfr_activities lists the record_set {}, which is"
    " not the root of another record set of this lock, and the lock has no parent"
)


def _reference(digest: str) -> dict[str, str]:
    return {"kind": "record_set", "digest": digest}


def test_a_record_set_of_the_same_lock_may_be_an_input() -> None:
    """With no parent, a reference names the data root of another entry."""
    validate_lock(_changed(EXAMPLE, (_INPUTS, [_ARTIFACT, _reference(_PUBCHEM_ROOT)])))


@pytest.mark.parametrize("digest", ["sha256:" + "0" * 64, _CHEMBL_ROOT])
def test_a_record_set_reference_outside_the_lock_or_to_itself_is_refused(
    digest: str,
) -> None:
    """An entry does not count for itself, and no parent is there to check."""
    _refused(
        _changed(EXAMPLE, (_INPUTS, [_ARTIFACT, _reference(digest)])),
        _NOT_ANOTHER.format(digest),
    )


def test_another_entry_with_the_same_root_counts() -> None:
    """Two entries may share a data root; each is another entry's input."""
    lock = _changed(
        EXAMPLE,
        (("content", "record_sets", 0, "root_sha256"), _PUBCHEM_ROOT),
        (_INPUTS, [_ARTIFACT, _reference(_PUBCHEM_ROOT)]),
    )
    validate_lock(lock)


@pytest.mark.parametrize(
    ("lock", "index"),
    [(EXAMPLE, 1), (EXAMPLE, 2), (BY_ID["lock-unknown-source"]["input"]["lock"], 0)],
)
def test_an_id_list_in_a_lock_is_null_or_not_empty(lock: Any, index: int) -> None:  # noqa: ANN401 - a JSON value
    """An empty list is never read as no list."""
    select = ("content", "sources", index, "select")
    _refused(
        _changed(lock, ((*select, "ids"), []), ((*select, "missing"), [])),
        f"content.sources[{index}].select.ids: the array needs at least 1"
        " element(s), and has 0",
    )


@pytest.mark.parametrize(
    ("index", "name", "message"),
    [
        (3, "rcsb.validation_reports", "rcsb has no record set validation_reports"),
        (1, "pubchem.properties", "pubchem has no record set properties"),
        (0, "chembl.other", None),
        (0, "aaa.anything", None),
    ],
)
def test_a_derived_lock_names_only_listed_record_sets_of_built_in_sources(
    index: int, name: str, message: str | None
) -> None:
    """A derived lock has no sources, and its names still tell."""
    lock = _changed(
        DERIVED,
        (("content", "record_sets", index, "name"), name),
        (("licensing", "record_sets", index, "name"), name),
    )
    if message is None:
        validate_lock(lock)
    else:
        _refused(lock, f"content.record_sets[{index}].name: {message}")


@pytest.mark.parametrize(
    ("vector", "message"),
    [
        (
            "read-pubchem-bioactivities-dated-rejected",
            "the tier of pubchem.bioactivities is exact or forward",
        ),
        (
            "read-pubchem-bioactivity-links-exact-rejected",
            "the tier of pubchem.bioactivity_compound_links is forward",
        ),
        (
            "read-pubchem-bioactivities-listed-inputs-rejected",
            "the inputs of pubchem.bioactivities are observed artifacts",
        ),
    ],
)
def test_a_bioactivity_record_set_has_its_tiers_and_observed_inputs(
    vector: str, message: str
) -> None:
    """The message names the record set and every tier that it may have."""
    base = BY_ID["lock-pubchem-parts"]["input"]["lock"]
    lock = changed_lock(base, BY_ID[vector]["input"]["changes"])
    _refused(lock, f"content: record_sets: {message}")
