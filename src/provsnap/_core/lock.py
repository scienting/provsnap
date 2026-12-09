# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The lock document: its top level, `content`, artifacts, and `context`.

Implements "Top Level and General Rules", "`content`", "`context`", and
"The Lock Document: Artifacts" in the lock specification (`docs/spec/lock-v1.md`).
It also checks the rules that tie the sources, artifacts, and record sets of
`content` together, and the rules of "The Derivation Record" in the lock
specification that bind a whole derived lock. Among them are the tiers and the
inputs of the `pubchem` bioactivity record sets, from "Options of the
Built-in Sources" in the lock specification and ADR 0057, PubChem
Bioactivities. The parts of `content` are in `provsnap._core.selection` and
`provsnap._core.derivation`. We follow ADR 0017, The Lock in Three Parts:
Content, Licensing, Context, for the three parts, and ADR 0027, Derivation
Records, for a derived lock. ADR 0010, Pydantic 2, Strict and Frozen, with
JSON-Native Lock Fields, gives the reasons for the models and their JSON
Schema.

`validate_lock` and `validate_content` check a parsed JSON value against
these models, which is the last step of "Strict Reading" in the lock
specification. They never compute an ID:
`provsnap._core.reader` checks both IDs over the parsed value first, and a
writer computes them with `provsnap._core.canonical`, over the same value it
writes.

The filename rules of "The Lock Document: Artifacts" in the lock specification
have a condition of their own, `lock.unsafe_name`. They are checked after every
other rule of the lock, so a lock that breaks one of them and another rule as
well is `lock.invalid_structure`. The models therefore check only that the
`name` of an artifact and of the retrieval manifest is a string.
`check_file_name` and `check_artifact_names` check the rest: the form of a
filename, which is never `.` or `..`, and the rule that no two artifacts of one
source have names that are equal after ASCII lowercasing. Letter case is folded
by an explicit ASCII table, never by the Unicode database, as ADR 0019, Unicode
Without Normalization, requires. ADR 0028, Lock Versioning and Strict Reading, gives
the reasons for the order of the checks.
"""

import itertools
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Final, Self

from pydantic import AfterValidator, Field, ValidationError, model_validator

from provsnap._core.canonical import SHOWN, JsonValue, ascii_lowercase
from provsnap._core.derivation import (
    LicenseFilterTransform,
    RecordSet,
    WindowTransform,
)
from provsnap._core.errors import LockStructureError, UnsafeNameError
from provsnap._core.licensing import Licensing
from provsnap._core.model import (
    FILE_NAME_PATTERN,
    NOT_FILE_NAMES,
    Array,
    Count,
    Digest,
    FileName,
    Model,
    One,
    Printable,
    SourceId,
    Timestamp,
    ascending,
    first_error_type,
    rule_error,
    validation_message,
)
from provsnap._core.selection import ChemblSource, Source

LOCK_VERSION = 1
"""The lock version that this module reads and writes."""

NAME_PATTERN = "^[a-z0-9][a-z0-9._-]{0,63}$"
"""The recipe's name."""

VERSION_PATTERN = "^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$"
"""The recipe's version."""

UPSTREAM_STATE_PATTERN = r"^[\x20-\x7e]{1,255}$"
"""A state marker that an adapter observed."""

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
"""The JSON Schema dialect of `lock_json_schema`."""

FILES_RECORD_SET = "rcsb.files"
"""The record set that describes files and reads none."""

BIOACTIVITY_TIERS: Mapping[str, tuple[str, ...]] = {
    "pubchem.bioactivities": ("exact", "forward"),
    "pubchem.bioactivity_compound_links": ("forward",),
    "pubchem.bioactivity_summaries": ("dated", "forward"),
    "pubchem.bioactivity_target_links": ("forward",),
}
"""The tiers that each `pubchem` bioactivity record set may have.

They hold in a lock made from a recipe, where each of these record sets is
read from observed artifacts. Pinned assay versions let deposited rows be
`exact`; the bulk file is rewritten in place, so its summary rows are
`dated` at best.
"""

RecipeName = Annotated[str, Field(pattern=NAME_PATTERN)]
"""The recipe's name."""

RecipeVersion = Annotated[str, Field(pattern=VERSION_PATTERN)]
"""The recipe's version, as written."""

UpstreamState = Annotated[str, Field(pattern=UPSTREAM_STATE_PATTERN)]
"""1 to 255 printable ASCII characters, spaces included."""

UNSAFE_NAME: Final = "lock.unsafe_name"
"""The code of `UnsafeNameError`, as a literal for a model's rule."""

_FILE_NAME = re.compile(FILE_NAME_PATTERN, re.ASCII)


class Artifact(Model):
    """One pinned artifact that a record set reads.

    Attributes:
        source: The `id` of a source of this lock.
        name: The last segment of the path under which upstream publishes
            the file: a filename, unique within its source also when letter
            case is ignored.
        content_sha256: The digest of its bytes, after one layer of gzip, if
            any, is removed.

    The model checks `name` only as a string. The filename rules are checked
    after every other rule of a lock, so `validate_content`, `validate_lock`,
    and `Lock` check them, never this model alone: an artifact is built
    through them before its name becomes a path.
    """

    source: SourceId
    name: FileName
    content_sha256: Digest


def _quoted(name: str) -> str:
    # A long name is cut before it is quoted, and its length is given.
    if len(name) <= SHOWN:
        return repr(name)
    return f"{name[:SHOWN]!r}... ({len(name)} characters)"


def check_file_name(name: str, where: str) -> None:
    """Check that a name is a filename.

    A filename is 1 to 255 printable ASCII characters, with no space, `/`,
    or backslash, and it is neither `.` nor `..`, which name a directory.

    Args:
        name: The name, a string.
        where: Its location in the lock, for the message, such as
            `context.retrieval_manifest.name`.

    Raises:
        UnsafeNameError: If the name is not a filename.
    """
    # `fullmatch` takes the whole string, so a final linefeed never passes as
    # the end that `$` would find before it.
    if _FILE_NAME.fullmatch(name) is None:
        msg = (
            f"{where}: {_quoted(name)} is not a filename, which is 1 to 255"
            " printable ASCII characters with no space, /, or backslash"
        )
        raise UnsafeNameError(msg)
    if name in NOT_FILE_NAMES:
        msg = f"{where}: {name!r} names a directory and is not a filename"
        raise UnsafeNameError(msg)


def check_artifact_names(artifacts: Sequence[Artifact]) -> None:
    """Check the filename rules of a lock's `artifacts`.

    Each `name` is a filename. No two artifacts of one source have names that
    are equal after ASCII lowercasing, even when they do not stand side by side
    in the array; artifacts of two sources may.

    Args:
        artifacts: The `artifacts` of `content`, in their order.

    Raises:
        UnsafeNameError: If a name is not a filename, or equals the name of
            an earlier artifact of its source after ASCII lowercasing. The
            message names the first such artifact.
    """
    earlier: dict[tuple[str, str], int] = {}
    for index, artifact in enumerate(artifacts):
        where = f"content.artifacts[{index}].name"
        check_file_name(artifact.name, where)
        folded = (artifact.source, ascii_lowercase(artifact.name))
        first = earlier.setdefault(folded, index)
        if first != index:
            msg = (
                f"{where}: {artifact.name!r} and the name of content.artifacts"
                f"[{first}], {artifacts[first].name!r}, are one name of the"
                f" source {artifact.source} after ASCII lowercasing"
            )
            raise UnsafeNameError(msg)


def _in_order(artifacts: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    # No artifact sorts before the one in front of it. Two with one source and
    # one name break a filename rule instead, which is checked last.
    keys = [(artifact.source, artifact.name) for artifact in artifacts]
    if any(after < before for before, after in itertools.pairwise(keys)):
        msg = "the array is not sorted by source, then name"
        raise rule_error(msg)
    return artifacts


class Content(Model):
    """Everything that defines the dataset.

    Its parsed JSON value is what `provsnap._core.canonical.snapshot_id`
    hashes.

    Attributes:
        name: The recipe's name.
        version: The recipe's version, as written.
        parents: The snapshot IDs of the locks this lock was derived from,
            sorted. Empty for a lock made from a recipe.
        sources: The sources, sorted by ID. Empty exactly when `parents`
            is not.
        artifacts: The pinned artifacts that record sets read, sorted by
            source, then name. Two with one source and one name break a
            filename rule, not the order. Empty when `parents` is not.
        record_sets: The record sets, sorted by name.

    The model checks the names of its artifacts only as strings, and so does
    its order; `validate_content`, `validate_lock`, and `Lock` check the
    filename rules, never this model alone.
    """

    name: RecipeName
    version: RecipeVersion
    parents: Annotated[Array[Digest], ascending()]
    sources: Annotated[Array[Source], ascending(lambda source: source.id, "by id")]
    artifacts: Annotated[Array[Artifact], AfterValidator(_in_order)]
    record_sets: Annotated[
        Array[RecordSet], ascending(lambda item: item.name, "by name")
    ]

    @model_validator(mode="after")
    def _the_parts_agree(self) -> Self:
        if bool(self.parents) == bool(self.sources):
            msg = "sources is empty exactly when parents is not"
            raise rule_error(msg)
        if self.parents:
            _check_derived_lock(self)
        else:
            _check_lock_from_recipe(self)
        _check_artifacts(self)
        _check_derivation_transforms(self)
        return self


def _check_lock_from_recipe(content: Content) -> None:
    # One record set for each one that a selection requests, and a record_set
    # reference names another record set of this lock. By
    # "Options of the Built-in Sources" in the lock specification, `rcsb.files`
    # describes its files, and a query's record set has the schema its declared
    # columns make.
    requested = {
        f"{source.id}.{short}"
        for source in content.sources
        for short in source.select.record_sets
    }
    present = {record_set.name for record_set in content.record_sets}
    if present != requested:
        msg = (
            "record_sets has one entry for each record set that a selection"
            f" requests: it lacks {sorted(requested - present)} and has"
            f" {sorted(present - requested)}"
        )
        raise rule_error(msg)
    by_name = {record_set.name: record_set for record_set in content.record_sets}
    files = by_name.get(FILES_RECORD_SET)
    if files is not None and files.inputs != "observed":
        msg = (
            f"record_sets: {FILES_RECORD_SET} describes its files, so its inputs"
            " are observed and it lists none"
        )
        raise rule_error(msg)
    _check_bioactivity_tiers(by_name)
    for source in content.sources:
        if isinstance(source, ChemblSource):
            for query in source.select.options.queries:
                name = f"{source.id}.{query.name}"
                if by_name[name].schema_sha256 != query.schema_sha256:
                    msg = (
                        f"record_sets: the schema_sha256 of {name} is not the hash"
                        " of the description that its query declares"
                    )
                    raise rule_error(msg)
    _check_references_within(content)


def _check_bioactivity_tiers(by_name: Mapping[str, RecordSet]) -> None:
    # The bioactivity record sets of `pubchem` are read from observed artifacts,
    # and each has the tiers that "Options of the Built-in Sources" in the lock
    # specification allows it.
    for name, tiers in BIOACTIVITY_TIERS.items():
        record_set = by_name.get(name)
        if record_set is None:
            continue
        if record_set.inputs != "observed":
            msg = f"record_sets: the inputs of {name} are observed artifacts"
            raise rule_error(msg)
        if record_set.tier not in tiers:
            msg = f"record_sets: the tier of {name} is {' or '.join(tiers)}"
            raise rule_error(msg)


def _check_references_within(content: Content) -> None:
    # With no parent, a reference of kind record_set is the data root of
    # another entry of the same lock; an entry does not count for itself,
    # though another with the same root does.
    roots = Counter(record_set.root_sha256 for record_set in content.record_sets)
    for record_set in content.record_sets:
        for ref in record_set.derived_from:
            others = roots[ref.digest] - (ref.digest == record_set.root_sha256)
            if ref.kind == "record_set" and others == 0:
                msg = (
                    f"record_sets: {record_set.name} lists the record_set"
                    f" {ref.digest}, which is not the root of another record set"
                    " of this lock, and the lock has no parent"
                )
                raise rule_error(msg)


def _check_derived_lock(content: Content) -> None:
    # A derived lock lists no artifacts, and each of its record sets lists its
    # inputs, one of them a record set.
    if content.artifacts:
        msg = "artifacts is empty in a derived lock"
        raise rule_error(msg)
    for record_set in content.record_sets:
        if not any(ref.kind == "record_set" for ref in record_set.derived_from):
            msg = (
                f"record_sets: {record_set.name} of a derived lock has a listed"
                " input of the kind record_set"
            )
            raise rule_error(msg)


def _check_artifacts(content: Content) -> None:
    # The lock lists exactly the pinned artifacts that some record set reads,
    # each from a source of this lock.
    sources = {source.id for source in content.sources}
    listed = {artifact.content_sha256 for artifact in content.artifacts}
    for artifact in content.artifacts:
        if artifact.source not in sources:
            msg = f"artifacts: {artifact.source} is not a source of this lock"
            raise rule_error(msg)
    referenced: set[str] = set()
    for record_set in content.record_sets:
        for ref in record_set.derived_from:
            if ref.kind == "artifact":
                if ref.digest not in listed:
                    msg = (
                        f"record_sets: {record_set.name} reads the artifact"
                        f" {ref.digest}, which content.artifacts does not list"
                    )
                    raise rule_error(msg)
                referenced.add(ref.digest)
    unread = listed - referenced
    if unread:
        msg = f"artifacts: no record set reads {min(unread)}"
        raise rule_error(msg)


def _check_derivation_transforms(content: Content) -> None:
    # A lock derived by version 1 of `provsnap.window` or
    # `provsnap.license_filter` has one parent and one transform for all.
    transforms = [record_set.transform for record_set in content.record_sets]
    if any(
        isinstance(transform, WindowTransform | LicenseFilterTransform)
        for transform in transforms
    ) and (len(content.parents) != 1 or any(t != transforms[0] for t in transforms)):
        msg = (
            "a lock derived by a provsnap transform has one parent and the same"
            " transform for every record set"
        )
        raise rule_error(msg)


class Program(Model):
    """The program that wrote the lock.

    Attributes:
        name: Its name, such as `provsnap`.
        version: Its version.
    """

    name: Printable
    version: Printable


class Adapter(Model):
    """One adapter that ran.

    Attributes:
        id: The source ID it serves.
        distribution: The installed package that supplied it.
        version: That package's version.
    """

    id: SourceId
    distribution: Printable
    version: Printable


class Environment(Model):
    """The environment of the run.

    Attributes:
        python: The Python version.
        pyarrow: The pyarrow version.
        sqlite: The SQLite version.
        platform: The platform, such as `linux-64`.
    """

    python: Printable
    pyarrow: Printable
    sqlite: Printable
    platform: Printable


class RetrievalManifest(Model):
    """The retrieval manifest of the run: what was retrieved, from where, and when.

    Attributes:
        name: The manifest's filename in the snapshot directory.
        rows: The number of retrievals it lists.
        sha256: The digest string of the file's bytes.

    The model checks `name` only as a string. `validate_lock` and `Lock`
    check the filename rules, never this model alone.
    """

    name: FileName
    rows: Count
    sha256: Digest


class Retrieval(Model):
    """When one source was read.

    Attributes:
        source: The source ID.
        started_at: When reading began, as a timestamp string.
        finished_at: When it ended, as a timestamp string.
        upstream_state: A state marker that the adapter observed, such as
            the PDB's update ID, or `None`.
    """

    source: SourceId
    started_at: Timestamp
    finished_at: Timestamp
    upstream_state: UpstreamState | None


class Context(Model):
    """What differs between rebuilds, covered by neither ID.

    A reader never fetches, opens, or runs anything that `context` names.

    Attributes:
        created_at: When the lock was written.
        tool: The program that wrote it.
        adapters: The adapters that ran, sorted by ID.
        environment: The environment of the run.
        retrieval_manifest: The retrieval manifest, or `None` when the run
            fetched nothing.
        retrievals: When each source was read, sorted by source.

    The model checks the manifest's name only as a string. `validate_lock`
    and `Lock` check the filename rules, never this model alone.
    """

    created_at: Timestamp
    tool: Program
    adapters: Annotated[Array[Adapter], ascending(lambda item: item.id, "by id")]
    environment: Environment
    retrieval_manifest: RetrievalManifest | None
    retrievals: Annotated[
        Array[Retrieval], ascending(lambda item: item.source, "by source")
    ]


class Lock(Model):
    """A whole lock document, lock version 1.

    The model does not check the two IDs, which only the parsed JSON value
    can give; `provsnap._core.reader.read_lock` checks them before it builds
    the model. `licensing` is the section model of
    `provsnap._core.licensing`, which checks its own rules, the check of the
    verdict against its own reason codes included; the lock checks it against
    `content`.

    Attributes:
        lock_version: 1.
        snapshot_id: The digest of `content`.
        licensing_id: The digest of `licensing`.
        content: Everything that defines the dataset.
        licensing: The license assessment of the dataset.
        context: What differs between rebuilds.
    """

    lock_version: One
    snapshot_id: Digest
    licensing_id: Digest
    content: Content
    licensing: Licensing
    context: Context

    @model_validator(mode="after")
    def _licensing_fits_content(self) -> Self:
        # One licensing entry per record set, in order, with counts that sum to
        # its records, as "`licensing`" in the lock specification requires.
        record_sets = [
            (entry.name, entry.records) for entry in self.content.record_sets
        ]
        try:
            self.licensing.check_record_counts(record_sets)
        except LockStructureError as error:
            raise rule_error(str(error)) from None
        return self

    @model_validator(mode="after")
    def _names_are_filenames(self) -> Self:
        # The filename rules, after every other rule of the lock: pydantic runs
        # a model's own validators once its members are valid, in the order
        # they are defined, so this one runs last.
        try:
            check_artifact_names(self.content.artifacts)
            manifest = self.context.retrieval_manifest
            if manifest is not None:
                check_file_name(manifest.name, "context.retrieval_manifest.name")
        except UnsafeNameError as error:
            raise rule_error(str(error), UNSAFE_NAME) from None
        return self


def validate_lock(value: JsonValue) -> Lock:
    """Check a parsed lock against "The Lock Document" in the lock specification.

    The filename rules are checked last, so a lock that breaks one of them
    and another rule as well is `lock.invalid_structure`.

    Args:
        value: The lock, as parsed JSON.

    Returns:
        The lock's model.

    Raises:
        LockStructureError: If the lock breaks one of those rules, other than
            a filename rule: a member is absent or unknown, a value has the
            wrong type or form, an array is not sorted, or a cross-field rule
            is broken. The message names the first such place.
        UnsafeNameError: If the lock breaks no other rule, and the `name` of
            an artifact or of the retrieval manifest is not a filename, or two
            artifacts of one source have names that are equal after ASCII
            lowercasing.
    """
    try:
        return Lock.model_validate(value)
    except ValidationError as error:
        message = validation_message(error, "lock")
        if first_error_type(error) == UNSAFE_NAME:
            raise UnsafeNameError(message) from None
        raise LockStructureError(message) from None


def validate_content(value: JsonValue) -> Content:
    """Check a parsed `content` against every rule of the lock document for it.

    A writer checks the `content` it built before it computes the snapshot
    ID over the same value. The filename rules of its artifacts are checked
    last, as `validate_lock` checks them.

    Args:
        value: The `content` member, as a JSON value.

    Returns:
        Its model.

    Raises:
        LockStructureError: If it breaks a rule other than a filename rule,
            as `validate_lock` says.
        UnsafeNameError: If it breaks no other rule, and an artifact's name is
            not a filename, or two artifacts of one source have names that are
            equal after ASCII lowercasing.
    """
    try:
        content = Content.model_validate(value)
    except ValidationError as error:
        message = validation_message(error, "content", inside=True)
        raise LockStructureError(message) from None
    check_artifact_names(content.artifacts)
    return content


def lock_json_schema() -> dict[str, Any]:
    """Return the JSON Schema of a lock, generated from `Lock`.

    The schema states the member sets, types, and patterns of a lock. It
    cannot state the order of arrays or the rules that tie members together,
    which only `validate_lock` checks.

    Returns:
        The schema, in the JSON Schema 2020-12 dialect.
    """
    return {"$schema": SCHEMA_DIALECT, **Lock.model_json_schema()}


def lock_json_schema_text() -> str:
    """Return the JSON Schema of a lock as the text that the docs ship.

    Returns:
        `lock_json_schema` as JSON with sorted keys, an indent of two
        spaces, ASCII only, and a final linefeed.
    """
    return json.dumps(lock_json_schema(), indent=2, sort_keys=True) + "\n"
