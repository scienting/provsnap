# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Record sets and the derivation record.

Implements "Record Sets" and "The Derivation Record" in the lock specification
(`docs/spec/lock-v1.md`): a record-set entry and its tier, and what a record
set was made from, by what, and how far it can be made again. It includes
the exact shape of the two derivation transforms of provsnap 0.1,
`provsnap.window` and `provsnap.license_filter`, at version 1. ADR 0026,
As-of Tiers and the Outcomes of Sync, Verify, and Diff, gives the reasons for
the tiers, and ADR 0027, Derivation Records, for the derivation record.

A transform is one of three models, chosen by its `id` and `version`:
`WindowTransform`, `LicenseFilterTransform`, and `OtherTransform` for any
other transform, or another version of those two, whose `params` follow
only the general rules of "Top Level and General Rules" in the lock
specification. The rules that tie record sets to the rest of the lock, such
as the one parent of a derived lock, are in `provsnap._core.lock`.
"""

from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    ConfigDict,
    Discriminator,
    Field,
    model_validator,
)

from provsnap._core.canonical import MAX_INTEGER, JsonValue
from provsnap._core.errors import InternalError
from provsnap._core.model import (
    TAG_MARK,
    Array,
    Count,
    DateString,
    Digest,
    EmptyArray,
    LicenseId,
    Model,
    NonEmptyArray,
    One,
    Params,
    Printable,
    RecordSetName,
    ascending,
    rule_error,
    tag,
)
from provsnap._core.selection import (
    PUBCHEM_RECORD_SETS,
    RCSB_RECORD_SETS,
    WindowExcluded,
    WindowRole,
    window_bounds,
)

Tier = Literal["exact", "membership", "dated", "forward"]
"""What upstream alone lets a later rebuild prove.

The order is from strongest to weakest.
"""

Inputs = Literal["listed", "observed"]
"""Whether `derived_from` names every input."""

ReferenceKind = Literal["artifact", "license_map", "record_set"]
"""What a typed reference names."""

Recompute = Literal["exact", "pinned"]
"""How far a record set can be made again."""

TIERS = ("exact", "membership", "dated", "forward")
"""The values of `Tier`, from strongest to weakest."""

INPUTS = ("listed", "observed")
"""The values of `Inputs`."""

REFERENCE_KINDS = ("artifact", "license_map", "record_set")
"""The values of `ReferenceKind`."""

RECOMPUTES = ("exact", "pinned")
"""The values of `Recompute`."""

WINDOW_TRANSFORM = "provsnap.window"
"""The transform that keeps the records whose own date fits a window."""

LICENSE_FILTER_TRANSFORM = "provsnap.license_filter"
"""The transform that keeps the records whose license is in a list."""

DERIVATION_TRANSFORMS = (LICENSE_FILTER_TRANSFORM, WINDOW_TRANSFORM)
"""The two derivation transforms of provsnap 0.1."""

TRANSFORM_ID_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"
"""Dotted lowercase names."""

MAX_TRANSFORM_ID_LENGTH = 128
"""The most characters a transform ID may have."""

_BUILT_IN_VERSION_1: dict[str, JsonValue] = {
    "required": ["id", "version"],
    "properties": {
        "id": {"enum": list(DERIVATION_TRANSFORMS)},
        "version": {"const": 1},
    },
}

TransformId = Annotated[
    str, Field(pattern=TRANSFORM_ID_PATTERN, max_length=MAX_TRANSFORM_ID_LENGTH)
]
"""A transform ID: dotted lowercase names of at most 128 characters."""

TransformVersion = Annotated[int, Field(ge=1, le=MAX_INTEGER)]
"""A transform version: an integer of at least 1."""


class Reference(Model):
    """A typed reference to one input of a record set.

    Attributes:
        kind: `artifact` for the `content_sha256` of a pinned artifact,
            `record_set` for the data root of an input record set, or
            `license_map` for the license root of an input record set.
        digest: The digest it names.
    """

    kind: ReferenceKind
    digest: Digest


class Tool(Model):
    """An outside program that a transform ran.

    Attributes:
        name: The program's name.
        version: The program's version.
    """

    name: Printable
    version: Printable


NoTools = EmptyArray[Tool]
"""The tools of a transform that runs no outside program: none."""


class WindowParams(Model):
    """The `params` of `provsnap.window`, version 1.

    The bounds make a valid window: at least one is present, and `since` is
    earlier than `before`.

    Attributes:
        role: The date role the window tests: `date.public`.
        since: The inclusive lower bound, or `None`.
        before: The exclusive upper bound, or `None`.
    """

    role: WindowRole
    since: DateString | None
    before: DateString | None

    @model_validator(mode="after")
    def _the_bounds_make_a_window(self) -> Self:
        window_bounds(self.since, self.before)
        return self


class LicenseFilterParams(Model):
    """The `params` of `provsnap.license_filter`, version 1.

    Attributes:
        licenses: The license IDs whose records are kept, sorted, not empty.
    """

    licenses: Annotated[NonEmptyArray[LicenseId], ascending()]


class WindowTransform(Model):
    """Version 1 of `provsnap.window`.

    It keeps the records of its input whose own public date fits the window.

    Attributes:
        id: `provsnap.window`.
        version: 1.
        params: The window.
        seed: `None`: it draws no random value.
        tools: Empty: it runs no outside program.
    """

    id: Literal["provsnap.window"]
    version: One
    params: WindowParams
    seed: None
    tools: NoTools


class LicenseFilterTransform(Model):
    """Version 1 of `provsnap.license_filter`.

    It keeps the records of its input whose `_license` is in the list.

    Attributes:
        id: `provsnap.license_filter`.
        version: 1.
        params: The licenses to keep.
        seed: `None`: it draws no random value.
        tools: Empty: it runs no outside program.
    """

    id: Literal["provsnap.license_filter"]
    version: One
    params: LicenseFilterParams
    seed: None
    tools: NoTools


class OtherTransform(Model):
    """Any transform but version 1 of the two derivations.

    Its `params` have a closed shape per transform and version, which its
    own specification defines; a reader without it checks them only by the
    general rules of "Top Level and General Rules" in the lock specification.

    Attributes:
        id: The transform's dotted name.
        version: At least 1. It increases whenever the transform can produce
            a different record for the same input.
        params: The transform's parameters.
        seed: The random seed, when the transform uses one; otherwise
            `None`.
        tools: The outside programs it ran, sorted by name, then version.

    In the JSON Schema it excludes version 1 of the two derivations, so that
    the members of `Transform` are exclusive there, as they are here.
    """

    model_config = ConfigDict(json_schema_extra={"not": _BUILT_IN_VERSION_1})

    id: TransformId
    version: TransformVersion
    params: Params
    seed: Count | None
    tools: Annotated[
        Array[Tool],
        ascending(lambda tool: (tool.name, tool.version), "by name, then version"),
    ]

    @model_validator(mode="after")
    def _the_transform_is_not_built_in(self) -> Self:
        if self.version == 1 and self.id in DERIVATION_TRANSFORMS:
            msg = f"version 1 of {self.id} has a model of its own"
            raise rule_error(msg)
        return self


def _transform_tag(value: object) -> str:
    if isinstance(value, dict):
        transform_id, version = value.get("id"), value.get("version")
    else:
        transform_id = getattr(value, "id", None)
        version = getattr(value, "version", None)
    if type(version) is int and version == 1:
        if transform_id == WINDOW_TRANSFORM:
            return TAG_MARK + "window"
        if transform_id == LICENSE_FILTER_TRANSFORM:
            return TAG_MARK + "license_filter"
    return TAG_MARK + "other"


Transform = Annotated[
    Annotated[WindowTransform, tag("window")]
    | Annotated[LicenseFilterTransform, tag("license_filter")]
    | Annotated[OtherTransform, tag("other")],
    Discriminator(_transform_tag),
]
"""The `transform` of a record set: a model chosen by its ID and version."""

AnyTransform = WindowTransform | LicenseFilterTransform | OtherTransform
"""Any of the three transform models."""


_LISTED_RECORD_SETS = {"pubchem": PUBCHEM_RECORD_SETS, "rcsb": RCSB_RECORD_SETS}


def _a_listed_record_set(name: str) -> str:
    # `rcsb` and `pubchem` have only the record sets that
    # "Options of the Built-in Sources" in the lock specification lists, which
    # grow only by a decision record. A derived lock has no sources, and its
    # names still tell.
    for source_id, listed in _LISTED_RECORD_SETS.items():
        short = name.removeprefix(source_id + ".")
        if short != name and short not in listed:
            msg = f"{source_id} has no record set {short}"
            raise rule_error(msg)
    return name


class RecordSet(Model):
    """One element of `content.record_sets`.

    Attributes:
        name: `<source id>.<short name>`. A record set of `rcsb` or
            `pubchem` is one that "Options of the Built-in Sources" in the
            lock specification lists.
        tier: What upstream alone lets a later rebuild prove.
        records: The number of records, which is the number of leaves of
            both roots.
        schema_sha256: The schema hash.
        root_sha256: The data root.
        inputs: `listed` when `derived_from` names every input, which is
            then not empty; `observed` when an input is an observed
            artifact, and `derived_from` is then empty.
        derived_from: Typed references to the inputs, sorted by kind, then
            digest.
        transform: The transform that produced the record set.
        recompute: `exact` when the same inputs give the same data root on
            any machine; `pinned` when an outside tool may not reproduce it
            bit for bit.
        excluded: For `provsnap.window`, the counts of input records that
            were imprecise and undated; otherwise `None`.
    """

    name: Annotated[RecordSetName, AfterValidator(_a_listed_record_set)]
    tier: Tier
    records: Count
    schema_sha256: Digest
    root_sha256: Digest
    inputs: Inputs
    derived_from: Annotated[
        Array[Reference],
        ascending(lambda ref: (ref.kind, ref.digest), "by kind, then digest"),
    ]
    transform: Transform
    recompute: Recompute
    excluded: WindowExcluded | None

    @model_validator(mode="after")
    def _the_derivation_record_holds(self) -> Self:
        if (self.inputs == "listed") != bool(self.derived_from):
            msg = (
                "derived_from names every input and is not empty for listed"
                " inputs, and is empty for observed inputs"
            )
            raise rule_error(msg)
        if (self.excluded is not None) != (self.transform.id == WINDOW_TRANSFORM):
            msg = (
                "excluded is an object exactly when the transform is"
                f" {WINDOW_TRANSFORM}"
            )
            raise rule_error(msg)
        kinds = tuple(ref.kind for ref in self.derived_from)
        if isinstance(self.transform, WindowTransform):
            _check_derivation(self, kinds, ("record_set",))
        elif isinstance(self.transform, LicenseFilterTransform):
            _check_derivation(self, kinds, ("license_map", "record_set"))
        return self


def _check_derivation(
    record_set: RecordSet, kinds: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    # Version 1 of a derivation transform names exactly its inputs, which are
    # listed, and recomputes exactly.
    if kinds != expected or record_set.recompute != "exact":
        msg = (
            f"{record_set.transform.id} version 1 has inputs of the kinds"
            f" {', '.join(expected)}, listed, and recompute exact"
        )
        raise rule_error(msg)


def weakest_tier(tiers: Iterable[str]) -> str:
    """Return the weakest of some tiers.

    A record set of a derived lock has the weakest tier among its input
    record sets, in the order `exact`, `membership`, `dated`,
    `forward`.

    Args:
        tiers: The tiers of the input record sets.

    Returns:
        The weakest of them.

    Raises:
        InternalError: If there is no tier, or one is not a tier.

    Examples:
        >>> weakest_tier(["exact", "forward", "membership"])
        'forward'
    """
    ranks = []
    for tier in tiers:
        if tier not in TIERS:
            msg = f"{tier!r} is not a tier"
            raise InternalError(msg)
        ranks.append(TIERS.index(tier))
    if not ranks:
        msg = "a derived record set has at least one input"
        raise InternalError(msg)
    return TIERS[max(ranks)]
