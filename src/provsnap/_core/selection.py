# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Sources, pins, and selections, as a lock records them.

Implements "Sources and Pins", "`select`", "The Window", and
"Options of the Built-in Sources" in the lock specification
(`docs/spec/lock-v1.md`): the pin, the selection with its accounting of
`missing`, the window, and the `options` and ID forms of the three built-in
sources. The rules of dates, windows, `closed`, and `excluded` are those of
`provsnap._core.dates`, from "Date Semantics" in the lock specification.
ADR 0024, The Selection Recorded in the Lock, gives the reasons, and
ADR 0025, Date Windows and Record Dates, gives those of the window.

A source is one of four models, chosen by its `id`: `RcsbSource`,
`PubchemSource`, and `ChemblSource` for the sources that the lock
specification defines, and `OtherSource` for any other source ID. The
`options` of another source follow only the general rules of "Top Level and
General Rules" in the lock specification, as "Unknown Sources and
Transforms" in the lock specification requires.

A `pubchem` selection has up to three parts, and at least one: whole
headings, named compounds, and assays. `PubchemOptions` records each part by
itself, with the registry of a label restriction, and `PubchemSelect` checks
the rules that tie the parts to `select`: which record sets each part feeds,
the window, and the `missing` lists of two kinds of ID. ADR 0058, A PubChem
Selection in Two Parts, gives the reasons, and ADR 0057, PubChem
Bioactivities, those of the bioactivity part.
"""

from collections.abc import Iterable, Mapping
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Discriminator, Field, InstanceOf, model_validator

from provsnap._core import dates
from provsnap._core.canonical import MAX_INTEGER, JsonValue, canonical_json
from provsnap._core.errors import InternalError, InvalidWindowError
from provsnap._core.filters import SourceFilter
from provsnap._core.ids import is_csm_id
from provsnap._core.license_ids import is_reserved_license
from provsnap._core.model import (
    TAG_MARK,
    Array,
    Count,
    DateString,
    Digest,
    LicenseId,
    Model,
    NonEmptyArray,
    NonEmptyText,
    Options,
    Printable,
    ShortName,
    SourceId,
    ascending,
    at_most_max,
    rule_error,
    tag,
    thaw_object,
)
from provsnap._core.queries import Query

PinKind = Literal["as_of", "release", "rolling"]
"""How a source's state is fixed."""

MissingReason = Literal["removed", "not_found", "after_pin", "outside_window"]
"""Why a requested or discovered ID of `select.missing` is not selected."""

LinkedMissingReason = Literal["removed", "not_found"]
"""Why a linked compound of a `pubchem` whole-heading part is not selected."""

AssayMissingReason = Literal["removed", "not_found", "excluded_source"]
"""Why a requested assay of a `pubchem` bioactivity part is not read."""

WindowRole = Literal["date.public"]
"""The date roles a selection window may test."""

RcsbRecordSet = Literal[
    "assemblies",
    "binding_affinities",
    "citations",
    "entries",
    "files",
    "ligands",
    "nonpolymer_instances",
    "polymer_entities",
    "polymer_instances",
]
"""The record sets of `rcsb`."""

RcsbFileKind = Literal[
    "assembly_mmcif",
    "bcif",
    "ccd_cif",
    "mmcif",
    "sf_cif",
    "validation_cif",
    "validation_xml",
]
"""The file kinds of `rcsb`."""

RcsbReturnType = Literal["entry", "polymer_entity", "assembly", "non_polymer_entity"]
"""The Search API v2 return granularities of `rcsb`."""

RcsbContentType = Literal["computational", "experimental"]
"""The structure content types of `rcsb`."""

RcsbSimilarityKind = Literal["chemical", "sequence", "structure"]
"""The Search API v2 similarity query kinds of `rcsb`."""

PubchemRecordSet = Literal[
    "annotation_compound_links",
    "annotations",
    "bioactivities",
    "bioactivity_compound_links",
    "bioactivity_summaries",
    "bioactivity_target_links",
    "compounds",
]
"""The record sets of `pubchem`."""

HeadingType = Literal["Compound"]
"""The heading types of `pubchem`."""

Status = Literal["returned", "removed", "not_found", "after_pin", "omitted"]
"""What upstream answered for one requested ID, for the writer to reconcile."""

PIN_KINDS = ("as_of", "release", "rolling")
"""The values of `PinKind`."""

MISSING_REASONS = ("removed", "not_found", "after_pin", "outside_window")
"""The values of `MissingReason`."""

LINKED_MISSING_REASONS = ("removed", "not_found")
"""The values of `LinkedMissingReason`."""

ASSAY_MISSING_REASONS = ("removed", "not_found", "excluded_source")
"""The values of `AssayMissingReason`."""

WINDOW_ROLES = ("date.public",)
"""The values of `WindowRole`."""

RCSB_RECORD_SETS = (
    "assemblies",
    "binding_affinities",
    "citations",
    "entries",
    "files",
    "ligands",
    "nonpolymer_instances",
    "polymer_entities",
    "polymer_instances",
)
"""The values of `RcsbRecordSet`."""

RCSB_FILE_KINDS = (
    "assembly_mmcif",
    "bcif",
    "ccd_cif",
    "mmcif",
    "sf_cif",
    "validation_cif",
    "validation_xml",
)
"""The values of `RcsbFileKind`."""

RCSB_RETURN_TYPES = ("assembly", "entry", "non_polymer_entity", "polymer_entity")
"""The values of `RcsbReturnType`."""

RCSB_CONTENT_TYPES = ("computational", "experimental")
"""The values of `RcsbContentType`."""

RCSB_SIMILARITY_KINDS = ("chemical", "sequence", "structure")
"""The values of `RcsbSimilarityKind`."""

PUBCHEM_RECORD_SETS = (
    "annotation_compound_links",
    "annotations",
    "bioactivities",
    "bioactivity_compound_links",
    "bioactivity_summaries",
    "bioactivity_target_links",
    "compounds",
)
"""The values of `PubchemRecordSet`."""

ANNOTATION_RECORD_SETS = ("annotation_compound_links", "annotations")
"""The `pubchem` record sets of annotations and their compound links."""

BIOACTIVITY_RECORD_SETS = (
    "bioactivities",
    "bioactivity_compound_links",
    "bioactivity_summaries",
    "bioactivity_target_links",
)
"""The `pubchem` record sets that the bioactivity part feeds."""

HEADING_TYPES = ("Compound",)
"""The values of `HeadingType`."""

COMPLETE_SUFFIX = " (Complete)"
"""What PubChem appends to a heading to name its complete variant."""

STATUSES = ("returned", "removed", "not_found", "after_pin", "omitted")
"""The values of `Status`."""

BUILT_IN_SOURCES = ("chembl", "pubchem", "rcsb")
"""The sources that the lock specification defines."""

RELEASE_PATTERN = "^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$"
"""A release identifier."""

PDB_ID_PATTERN = "^(pdb_[0-9a-z]{8}|(AF|MA)_[0-9A-Z_-]{4,64})$"
"""The canonical form of an `rcsb` selection ID (experimental PDB or CSM)."""

CID_PATTERN = "^[1-9][0-9]{0,15}$"
"""The canonical form of a `pubchem` compound ID, and of an assay ID."""

REGISTRY_VERSION_PATTERN = "^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$"
"""The version of a license registry."""

_UPSTREAM_REASONS: dict[str, MissingReason] = {
    "removed": "removed",
    "not_found": "not_found",
    "after_pin": "after_pin",
    "omitted": "not_found",
}


def _not_reserved(label: str) -> str:
    if is_reserved_license(label):
        msg = f"{label} is a reserved ID, in some letter case, and never a label"
        raise rule_error(msg)
    return label


ReleaseId = Annotated[str, Field(pattern=RELEASE_PATTERN)]
"""A release identifier."""

PdbId = Annotated[str, Field(pattern=PDB_ID_PATTERN)]
"""An extended PDB ID in canonical form."""

Cid = Annotated[str, Field(pattern=CID_PATTERN), at_most_max("compound ID")]
"""A PubChem compound ID in canonical form."""

Aid = Annotated[str, Field(pattern=CID_PATTERN), at_most_max("assay ID")]
"""A PubChem assay ID in canonical form."""

Label = Annotated[LicenseId, AfterValidator(_not_reserved)]
"""A license label: a license ID that is not a reserved ID in any letter case."""

PinnedNumber = Annotated[int, Field(ge=1, le=MAX_INTEGER)]
"""The version or the revision of an assay: an integer of at least 1."""

RegistryVersion = Annotated[str, Field(pattern=REGISTRY_VERSION_PATTERN)]
"""The version of a license registry."""


class Pin(Model):
    """What fixes the state of a source.

    Attributes:
        kind: `as_of`, `release`, or `rolling`.
        as_of: The recipe's as-of date for `kind: as_of`; otherwise
            `None`.
        release: The release the source was read at; `None` exactly for
            `kind: rolling`.
    """

    kind: PinKind
    as_of: DateString | None
    release: ReleaseId | None

    @model_validator(mode="after")
    def _the_members_fit_the_kind(self) -> Self:
        if (self.as_of is not None) != (self.kind == "as_of"):
            msg = "as_of is a date exactly when the pin kind is as_of"
            raise rule_error(msg)
        if (self.release is None) != (self.kind == "rolling"):
            msg = "release is null exactly when the pin kind is rolling"
            raise rule_error(msg)
        return self


class Missing(Model):
    """One ID that was requested or discovered and is not selected.

    Attributes:
        id: The ID, in the source's canonical form.
        reason: `removed`, `not_found`, `after_pin`, or
            `outside_window`.
    """

    id: Printable
    reason: MissingReason


class PdbMissing(Model):
    """One `rcsb` ID that is not selected.

    Attributes:
        id: The extended PDB ID.
        reason: Why it is not selected.
    """

    id: PdbId
    reason: MissingReason


class CidMissing(Model):
    """One named `pubchem` compound that is not selected.

    Attributes:
        id: The compound ID.
        reason: Why it is not selected.
    """

    id: Cid
    reason: MissingReason


class LinkedMissing(Model):
    """One compound that a whole heading links and that is not selected.

    Attributes:
        id: The compound ID.
        reason: `removed` or `not_found`.
    """

    id: Cid
    reason: LinkedMissingReason


class AssayMissing(Model):
    """One requested assay that is not read.

    Attributes:
        id: The assay ID.
        reason: `removed`, `not_found`, or `excluded_source`.
    """

    id: Aid
    reason: AssayMissingReason


class WindowExcluded(Model):
    """A window's `excluded` object in a lock.

    The units or records that a window could not judge, as a reader
    validates them from a lockfile. The counts that a run computes are a
    `dates.Excluded`, from `dates.count_excluded`; a bad count there is a
    defect, and here it breaks the lock.

    Attributes:
        imprecise: The number whose date interval overlaps the window without
            fitting inside it.
        undated: The number with no public date.
    """

    imprecise: Count
    undated: Count


def window_bounds(since: str | None, before: str | None) -> dates.Window:
    """Build a window from the bounds of a lock, for a model's rule.

    The window has at least one bound, and `since` is earlier than
    `before`.

    Args:
        since: The inclusive lower bound, as a date string, or `None`.
        before: The exclusive upper bound, as a date string, or `None`.

    Returns:
        The window, as `provsnap._core.dates` takes it.

    Raises:
        PydanticCustomError: If the bounds do not make a window.
    """
    try:
        return dates.parse_window(since, before)
    except InvalidWindowError as error:
        raise rule_error(str(error)) from None


class Window(Model):
    """A selection window on the public date of each unit.

    At least one bound is present, and `since` is earlier than `before`.

    Attributes:
        role: The date role it tests: `date.public`.
        since: The inclusive lower bound, or `None`.
        before: The exclusive upper bound, or `None`.
        closed: Whether the window can gain members later, or `None`.
        excluded: The candidate units it could not judge.
    """

    role: WindowRole
    since: DateString | None
    before: DateString | None
    closed: bool | None
    excluded: WindowExcluded

    @model_validator(mode="after")
    def _the_bounds_make_a_window(self) -> Self:
        window_bounds(self.since, self.before)
        return self

    def bounds(self) -> dates.Window:
        """Return the window's bounds, as `provsnap._core.dates` takes them.

        Returns:
            The half-open window of the two bounds.
        """
        return window_bounds(self.since, self.before)


def _check_accounting(
    ids: tuple[str, ...] | None,
    missing: Iterable[Missing | PdbMissing | CidMissing],
    window: Window | None,
) -> None:
    # The accounting of "`select`" in the lock specification, as far as a
    # reader can check it. With an ID list, every missing ID is a requested
    # one. The reason outside_window needs an ID list and a window. With an ID
    # list and a window, each unit that the window excludes as imprecise or
    # undated is an outside_window entry.
    outside = 0
    requested = None if ids is None else set(ids)
    for entry in missing:
        if requested is not None and entry.id not in requested:
            msg = f"missing: {entry.id} is not in ids"
            raise rule_error(msg)
        if entry.reason == "outside_window":
            if requested is None or window is None:
                msg = "missing: outside_window needs an ID list and a window"
                raise rule_error(msg)
            outside += 1
    if requested is not None and window is not None:
        excluded = window.excluded.imprecise + window.excluded.undated
        if outside < excluded:
            msg = (
                f"missing: the window excludes {excluded} imprecise or undated"
                f" IDs, and {outside} are listed as outside_window"
            )
            raise rule_error(msg)


class RcsbOptions(Model):
    """The `options` of an `rcsb` selection.

    All seven members are always present, with defaults written out.

    Attributes:
        files: The file kinds, sorted.
        return_type: Search API v2 return granularity (default `"entry"`).
        results_content_type: Content types (default `("experimental",)`).
        sources: Source filter on `provenance_source`.
        filters: Normalized structured attribute filters, or `None`.
        similarity: Normalized similarity query clauses, or `None`.
        query: Canonical RFC 8785 JSON of a raw Search API v2 query, or `None`.
    """

    files: Annotated[Array[RcsbFileKind], ascending()]
    return_type: RcsbReturnType
    results_content_type: Annotated[NonEmptyArray[RcsbContentType], ascending()]
    sources: SourceFilter
    filters: Options | None
    similarity: NonEmptyArray[Options] | None
    query: NonEmptyText | None

    @model_validator(mode="after")
    def _the_options_agree(self) -> Self:
        if self.filters is not None and not self.filters:
            msg = "filters must not be empty when stated"
            raise rule_error(msg)
        if self.query is not None and (
            self.filters is not None or self.similarity is not None
        ):
            msg = "query is mutually exclusive with filters and similarity"
            raise rule_error(msg)
        if self.similarity is not None:
            keys: list[bytes] = []
            for item in self.similarity:
                kind = item.get("kind")
                if kind not in RCSB_SIMILARITY_KINDS:
                    msg = (
                        "each similarity clause must have kind in"
                        f" {', '.join(RCSB_SIMILARITY_KINDS)}"
                    )
                    raise rule_error(msg)
                keys.append(canonical_json(thaw_object(item)))
            if len(keys) != len(set(keys)) or keys != sorted(keys):
                msg = (
                    "similarity clauses must be strictly sorted by canonical JSON"
                    " with no duplicates"
                )
                raise rule_error(msg)
        return self


class HeadingEntry(Model):
    """One heading entry of a `pubchem` selection.

    An entry selects the annotations of its heading and heading type for which
    every restriction that it states holds. The two restrictions intersect,
    and the elements of one list are alternatives.

    Attributes:
        heading: The leaf heading, PubChem's `TOCHeading`, exactly as PubChem
            spells it.
        heading_type: `Compound`, the one heading type.
        sources: The source filter on the DSN of each annotation's source.
        labels: The license labels that the entry is restricted to, sorted; or
            `None` for no such restriction.
    """

    heading: NonEmptyText
    heading_type: HeadingType
    sources: SourceFilter
    labels: Annotated[NonEmptyArray[Label], ascending()] | None


_BY_HEADING = ascending(
    lambda entry: (entry.heading, entry.heading_type), "by heading, then heading_type"
)


class WholeHeadings(Model):
    """The whole-heading part of a `pubchem` selection, as a recipe fixes it.

    Attributes:
        entries: The headings that are read whole, sorted by heading, then
            heading type.
        linked_compounds: Whether the selection also takes the compounds that
            the annotations of this part link.
    """

    entries: Annotated[NonEmptyArray[HeadingEntry], _BY_HEADING]
    linked_compounds: bool


class HeadingsPart(WholeHeadings):
    """`options.headings` of a `pubchem` selection: the whole-heading part.

    Attributes:
        missing: The linked compounds that are not selected, sorted by ID,
            and empty when `linked_compounds` is false.
    """

    missing: Annotated[Array[LinkedMissing], ascending(lambda m: m.id, "by id")]

    @model_validator(mode="after")
    def _missing_needs_linked_compounds(self) -> Self:
        if self.missing and not self.linked_compounds:
            msg = "missing is empty when linked_compounds is false"
            raise rule_error(msg)
        return self


class CompoundsPart(Model):
    """`options.compounds` of a `pubchem` selection: the named-compound part.

    The named compounds themselves are `select.ids`.

    Attributes:
        all_headings: Whether every annotation that links a selected named
            compound is selected, under every heading.
        headings: The headings whose annotations are selected for the named
            compounds, and empty when `all_headings` is true.
    """

    all_headings: bool
    headings: Annotated[Array[HeadingEntry], _BY_HEADING]

    @model_validator(mode="after")
    def _all_or_listed(self) -> Self:
        if self.all_headings and self.headings:
            msg = "headings is empty when all_headings is true"
            raise rule_error(msg)
        return self

    def selects_annotations(self) -> bool:
        """Tell whether the part selects annotations at all.

        Returns:
            Whether it has a heading entry or `all_headings` is true.
        """
        return self.all_headings or bool(self.headings)


class AssayEntry(Model):
    """One assay that a `pubchem` selection reads, at the version it pins.

    Attributes:
        aid: The assay ID.
        version: The assay's own version, at least 1.
        revision: The assay's own revision, at least 1.
    """

    aid: Aid
    version: PinnedNumber
    revision: PinnedNumber


class AssaysPart(Model):
    """`options.assays` of a `pubchem` selection: the bioactivity part.

    Every requested assay is in `entries` or in `missing`, and in only one
    of them.

    Attributes:
        entries: The assays that are read, sorted by AID in byte order.
        sources: The source filter on the DSN of each assay's depositor.
        missing: The requested assays that are not read, sorted by ID.
    """

    entries: Annotated[Array[AssayEntry], ascending(lambda e: e.aid, "by aid")]
    sources: SourceFilter
    missing: Annotated[Array[AssayMissing], ascending(lambda m: m.id, "by id")]

    @model_validator(mode="after")
    def _every_assay_once(self) -> Self:
        read = {entry.aid for entry in self.entries}
        for entry in self.missing:
            if entry.id in read:
                msg = f"the assay {entry.id} is in entries and in missing"
                raise rule_error(msg)
            if entry.reason == "excluded_source" and not self.sources.filters():
                msg = "missing: excluded_source needs a source filter"
                raise rule_error(msg)
        if not self.entries and not self.missing:
            msg = "entries and missing are not both empty"
            raise rule_error(msg)
        return self


class LabelRegistry(Model):
    """`options.registry` of a `pubchem` selection.

    The registry whose rules gave each annotation the license that a label
    restriction compares, in the forms of `licensing.registry`.

    Attributes:
        version: The registry's own version.
        sha256: The digest string of the registry file's bytes.
    """

    version: RegistryVersion
    sha256: Digest


class PubchemOptions(Model):
    """The `options` of a `pubchem` selection.

    At least one of the three parts is an object.

    Attributes:
        assays: The bioactivity part, or `None`.
        compounds: The named-compound part, or `None`.
        headings: The whole-heading part, or `None`.
        registry: The registry of a label restriction: an object exactly when
            a heading entry of either part has `labels`.
    """

    assays: AssaysPart | None
    compounds: CompoundsPart | None
    headings: HeadingsPart | None
    registry: LabelRegistry | None

    @model_validator(mode="after")
    def _the_parts_hold(self) -> Self:
        if self.assays is None and self.compounds is None and self.headings is None:
            msg = "at least one of assays, compounds, and headings is an object"
            raise rule_error(msg)
        if (self.registry is not None) != self.labeled():
            msg = "registry is an object exactly when a heading entry has labels"
            raise rule_error(msg)
        return self

    def labeled(self) -> bool:
        """Tell whether a heading entry of either part has `labels`.

        Returns:
            Whether the selection depends on a license registry.
        """
        entries = [
            *(() if self.headings is None else self.headings.entries),
            *(() if self.compounds is None else self.compounds.headings),
        ]
        return any(entry.labels is not None for entry in entries)


PART_NAMES: Mapping[str, str] = {
    "assays": "bioactivity",
    "compounds": "named-compound",
    "headings": "whole-heading",
}
"""The name of each part of a `pubchem` selection, by its member of `options`."""


def pubchem_feeds(
    *,
    headings: bool,
    linked_compounds: bool,
    compounds: bool,
    compound_annotations: bool,
    assays: bool,
) -> dict[str, frozenset[str]]:
    """Return the record sets that each stated part of a `pubchem` selection feeds.

    The whole-heading part feeds the two annotation record sets, and
    `compounds` when it takes linked compounds. The named-compound part feeds
    `compounds`, and the two annotation record sets when it has a heading
    entry or `all_headings` is true. The bioactivity part feeds the four
    bioactivity record sets.

    Args:
        headings: Whether the selection has a whole-heading part.
        linked_compounds: Whether that part takes linked compounds.
        compounds: Whether the selection has a named-compound part.
        compound_annotations: Whether that part selects annotations.
        assays: Whether the selection has a bioactivity part.

    Returns:
        For each part that the selection has, by its member of `options`, the
        short names of the record sets it feeds.
    """
    feeds: dict[str, frozenset[str]] = {}
    if headings:
        linked = ("compounds",) if linked_compounds else ()
        feeds["headings"] = frozenset((*ANNOTATION_RECORD_SETS, *linked))
    if compounds:
        annotations = ANNOTATION_RECORD_SETS if compound_annotations else ()
        feeds["compounds"] = frozenset(("compounds", *annotations))
    if assays:
        feeds["assays"] = frozenset(BIOACTIVITY_RECORD_SETS)
    return feeds


def feeding_problem(
    record_sets: Iterable[str],
    feeds: Mapping[str, frozenset[str]],
    *,
    compound_annotations: bool,
    linked_compounds: bool,
) -> str | None:
    """Find a breach of what the parts of a `pubchem` selection feed.

    Every selected record set is fed by a stated part, and every stated part
    feeds a selected record set. A named-compound part with a heading entry or
    `all_headings` needs an annotation record set, and a whole-heading part
    that takes linked compounds needs `compounds`. A recipe and a lock are
    held to the same rule, which "Options of the Built-in Sources" in the lock
    specification states.

    Args:
        record_sets: The selected record sets.
        feeds: What each stated part feeds, from `pubchem_feeds`.
        compound_annotations: Whether the named-compound part selects
            annotations.
        linked_compounds: Whether the whole-heading part takes linked
            compounds.

    Returns:
        What is wrong, for a message, or `None` when the rule holds.
    """
    chosen = set(record_sets)
    unfed = sorted(chosen.difference(*feeds.values()))
    if unfed:
        return f"no part of the selection feeds the record set {unfed[0]}"
    for part, names in sorted(feeds.items()):
        if not names & chosen:
            return f"the {PART_NAMES[part]} part feeds none of the record sets"
    annotated = bool(chosen & set(ANNOTATION_RECORD_SETS))
    if "compounds" in feeds and compound_annotations and not annotated:
        return (
            "headings are asked of the named compounds, and the record sets hold"
            " no annotation record set"
        )
    if "headings" in feeds and linked_compounds and "compounds" not in chosen:
        return "linked_compounds is true, and the record sets leave out compounds"
    return None


class ChemblOptions(Model):
    """The `options` of a `chembl` selection.

    Attributes:
        queries: The declared queries, sorted by name.
    """

    queries: Annotated[Array[Query], ascending(lambda query: query.name, "by name")]


RecordSets = Annotated[NonEmptyArray[ShortName], ascending()]
"""The short names of the record sets a selection requests: sorted, not empty."""


class RcsbSelect(Model):
    """The selection of an `rcsb` source.

    Attributes:
        ids: The requested extended PDB IDs, sorted and not empty, or
            `None` when the window discovers the entries.
        missing: The IDs not selected, sorted by ID.
        record_sets: The requested record sets, sorted.
        window: The selection window, or `None`.
        options: The file kinds, which are not empty exactly when `files`
            is requested.
    """

    ids: Annotated[NonEmptyArray[PdbId], ascending()] | None
    missing: Annotated[Array[PdbMissing], ascending(lambda m: m.id, "by id")]
    record_sets: Annotated[NonEmptyArray[RcsbRecordSet], ascending()]
    window: Window | None
    options: RcsbOptions

    @model_validator(mode="after")
    def _the_parts_agree(self) -> Self:
        _check_accounting(self.ids, self.missing, self.window)
        if bool(self.options.files) != ("files" in self.record_sets):
            msg = "options.files is not empty exactly when files is requested"
            raise rule_error(msg)
        has_csm = any(is_csm_id(i) for i in (self.ids or ())) or any(
            is_csm_id(entry.id) for entry in self.missing
        )
        if has_csm and "computational" not in self.options.results_content_type:
            msg = (
                "Computed Structure Model IDs require computational in"
                " options.results_content_type"
            )
            raise rule_error(msg)
        return self


class PubchemSelect(Model):
    """The selection of a `pubchem` source.

    Attributes:
        ids: The named compounds, sorted and not empty, or `None` when the
            selection names none.
        missing: The named compounds not selected, sorted by ID, and empty
            when `ids` is `None`.
        record_sets: The requested record sets, sorted.
        window: The selection window, which tests the named compounds, or
            `None`.
        options: The parts of the selection.
    """

    ids: Annotated[NonEmptyArray[Cid], ascending()] | None
    missing: Annotated[Array[CidMissing], ascending(lambda m: m.id, "by id")]
    record_sets: Annotated[NonEmptyArray[PubchemRecordSet], ascending()]
    window: Window | None
    options: PubchemOptions

    @model_validator(mode="after")
    def _the_parts_agree(self) -> Self:
        _check_accounting(self.ids, self.missing, self.window)
        options = self.options
        if (options.compounds is not None) != (self.ids is not None):
            msg = "options.compounds is an object exactly when ids is not null"
            raise rule_error(msg)
        if self.ids is None and self.missing:
            msg = "missing is empty when ids is null"
            raise rule_error(msg)
        linked = options.headings is not None and options.headings.linked_compounds
        if self.window is not None and (self.ids is None or linked):
            msg = (
                "a window tests the named compounds, so it needs ids and does not"
                " stand beside linked compounds"
            )
            raise rule_error(msg)
        annotations = options.compounds is not None and (
            options.compounds.selects_annotations()
        )
        feeds = pubchem_feeds(
            headings=options.headings is not None,
            linked_compounds=linked,
            compounds=options.compounds is not None,
            compound_annotations=annotations,
            assays=options.assays is not None,
        )
        problem = feeding_problem(
            self.record_sets,
            feeds,
            compound_annotations=annotations,
            linked_compounds=linked,
        )
        if problem is not None:
            raise rule_error(problem)
        if options.headings is not None:
            _check_linked_missing(self.ids or (), self.missing, options.headings)
        return self


def _check_linked_missing(
    ids: Iterable[str], missing: Iterable[CidMissing], headings: HeadingsPart
) -> None:
    # Upstream gives one answer about a compound, so a linked compound that is
    # also named has its reason in `select.missing` as well, and the same one.
    named = set(ids)
    reasons = {entry.id: entry.reason for entry in missing}
    for entry in headings.missing:
        if entry.id not in named:
            continue
        if entry.id not in reasons:
            msg = (
                f"options.headings.missing: the compound {entry.id} is selected as"
                " a named compound"
            )
            raise rule_error(msg)
        if reasons[entry.id] != entry.reason:
            msg = (
                f"options.headings.missing: the compound {entry.id} has another"
                " reason in missing"
            )
            raise rule_error(msg)


class ChemblSelect(Model):
    """The selection of a `chembl` source.

    Attributes:
        ids: Always `None`: the queries discover the rows.
        missing: The IDs not selected, sorted by ID.
        record_sets: The names of the queries, sorted.
        window: The selection window, or `None`.
        options: The declared queries.
    """

    ids: None
    missing: Annotated[Array[Missing], ascending(lambda m: m.id, "by id")]
    record_sets: RecordSets
    window: Window | None
    options: ChemblOptions

    @model_validator(mode="after")
    def _the_parts_agree(self) -> Self:
        _check_accounting(self.ids, self.missing, self.window)
        if self.record_sets != tuple(query.name for query in self.options.queries):
            msg = "record_sets is not the list of the query names"
            raise rule_error(msg)
        return self


class Select(Model):
    """The selection of a source that the lock specification does not define.

    Its `options` follow only the general rules of "Top Level and General
    Rules" in the lock specification.

    Attributes:
        ids: The requested IDs, sorted and not empty, or `None`.
        missing: The IDs not selected, sorted by ID.
        record_sets: The requested record sets, sorted.
        window: The selection window, or `None`.
        options: What only the source's adapter understands.
    """

    ids: Annotated[NonEmptyArray[Printable], ascending()] | None
    missing: Annotated[Array[Missing], ascending(lambda m: m.id, "by id")]
    record_sets: RecordSets
    window: Window | None
    options: Options

    @model_validator(mode="after")
    def _the_parts_agree(self) -> Self:
        _check_accounting(self.ids, self.missing, self.window)
        return self


def _check_closed(pin: Pin, window: Window | None) -> None:
    # A bare lock cannot show whether the date is an accession date, so for an
    # as_of pin closed is null or the value that "`closed`" in the lock
    # specification computes, and for any other pin it is null.
    if window is None or dates.accepts_closed(
        pin.kind, pin.as_of, window.bounds(), closed=window.closed
    ):
        return
    if pin.kind == "as_of":
        msg = (
            "select.window.closed is null, or true exactly when before is set and"
            " on or before the day after as_of"
        )
    else:
        msg = "select.window.closed is null unless the pin kind is as_of"
    raise rule_error(msg)


class RcsbSource(Model):
    """The `rcsb` source: the RCSB PDB.

    Attributes:
        id: `rcsb`.
        pin: What fixes the source's state.
        select: What the recipe selects from it.
    """

    id: Literal["rcsb"]
    pin: Pin
    select: RcsbSelect

    @model_validator(mode="after")
    def _the_window_fits_the_pin(self) -> Self:
        _check_closed(self.pin, self.select.window)
        return self


class PubchemSource(Model):
    """The `pubchem` source.

    Attributes:
        id: `pubchem`.
        pin: What fixes the source's state.
        select: What the recipe selects from it.
    """

    id: Literal["pubchem"]
    pin: Pin
    select: PubchemSelect

    @model_validator(mode="after")
    def _the_window_fits_the_pin(self) -> Self:
        _check_closed(self.pin, self.select.window)
        return self


class ChemblSource(Model):
    """The `chembl` source.

    Attributes:
        id: `chembl`.
        pin: What fixes the source's state.
        select: The declared queries.
    """

    id: Literal["chembl"]
    pin: Pin
    select: ChemblSelect

    @model_validator(mode="after")
    def _the_window_fits_the_pin(self) -> Self:
        _check_closed(self.pin, self.select.window)
        return self


class OtherSource(Model):
    """A source that the lock specification does not define.

    In the JSON Schema its `id` excludes the built-in sources, so that
    the members of `Source` are exclusive there, as they are here.

    Attributes:
        id: The adapter ID, which is none of the built-in sources.
        pin: What fixes the source's state.
        select: What the recipe selects from it.
    """

    id: Annotated[
        SourceId,
        Field(json_schema_extra={"not": {"enum": list(BUILT_IN_SOURCES)}}),
    ]
    pin: Pin
    select: Select

    @model_validator(mode="after")
    def _the_source_is_not_built_in(self) -> Self:
        if self.id in BUILT_IN_SOURCES:
            msg = f"{self.id} is a built-in source and has a model of its own"
            raise rule_error(msg)
        _check_closed(self.pin, self.select.window)
        return self


def _source_tag(value: object) -> str:
    source_id: object = (
        value.get("id") if isinstance(value, dict) else getattr(value, "id", None)
    )
    for built_in in BUILT_IN_SOURCES:
        if source_id == built_in:
            return TAG_MARK + built_in
    return TAG_MARK + "other"


Source = Annotated[
    Annotated[RcsbSource, tag("rcsb")]
    | Annotated[PubchemSource, tag("pubchem")]
    | Annotated[ChemblSource, tag("chembl")]
    | Annotated[OtherSource, tag("other")],
    Discriminator(_source_tag),
]
"""One element of `content.sources`: a model chosen by the source's ID."""

AnySource = RcsbSource | PubchemSource | ChemblSource | OtherSource
"""Any of the four source models."""


class Accounting(Model):
    """The reconciliation of a selection's requested IDs.

    Attributes:
        selected: The IDs of the selected units, sorted.
        missing: The IDs not selected, sorted by ID.
        excluded: The counts of the window's `excluded`, as
            `dates.count_excluded` gives them, or `None` when the selection
            has no window.
    """

    selected: Array[str]
    missing: Array[Missing]
    excluded: InstanceOf[dates.Excluded] | None

    def value(self) -> dict[str, JsonValue]:
        """Return the accounting as a JSON value.

        Returns:
            `{"selected": [...], "missing": [{"id", "reason"}, ...],
            "excluded": {"imprecise", "undated"} or null}`.
        """
        excluded: JsonValue = None
        if self.excluded is not None:
            excluded = {
                "imprecise": self.excluded.imprecise,
                "undated": self.excluded.undated,
            }
        return {
            "selected": list(self.selected),
            "missing": [{"id": m.id, "reason": m.reason} for m in self.missing],
            "excluded": excluded,
        }


def account_selection(
    ids: Iterable[str],
    answers: Mapping[str, str],
    outcomes: Mapping[str, dates.Outcome] | None,
) -> Accounting:
    """Reconcile each requested ID against what upstream answered.

    Every requested ID is selected or listed in `missing`; none is dropped
    without a trace. An ID that upstream removed, does not have, or added
    after the pin is missing for that reason, which takes precedence; one
    that an otherwise successful answer left out is `not_found`. A returned
    ID whose unit does not pass the window is `outside_window`, and is also
    counted in `excluded` when its outcome is `imprecise` or `undated`.

    The caller gives each returned unit's outcome against the window, from
    `provsnap._core.dates.window_outcome`, and the counts come from
    `provsnap._core.dates.count_excluded`: the returned units are the
    candidates.

    Args:
        ids: The requested IDs, in canonical form.
        answers: For each requested ID, one of `STATUSES`: `returned`,
            `removed`, `not_found`, `after_pin`, or `omitted`.
        outcomes: For each returned ID, its outcome against the window.
            `None` when the selection has no window.

    Returns:
        The selected IDs, the missing IDs with their reasons, and the counts
        of `excluded`, all sorted in byte order.

    Raises:
        InternalError: If an ID has no answer, if an answer or an outcome is
            not one of its values, or if a returned ID has no outcome while
            the selection has a window.
    """
    selected: list[str] = []
    missing: list[Missing] = []
    judged: list[dates.Outcome] = []
    for one in sorted(set(ids)):
        status = answers.get(one)
        if status not in STATUSES:
            msg = f"{one}: {status!r} is not what upstream can answer"
            raise InternalError(msg)
        if status != "returned":
            missing.append(Missing(id=one, reason=_UPSTREAM_REASONS[status]))
            continue
        outcome = dates.Outcome.PASS if outcomes is None else outcomes.get(one)
        if type(outcome) is not dates.Outcome:
            msg = f"{one}: {outcome!r} is not an outcome of a window"
            raise InternalError(msg)
        judged.append(outcome)
        if outcome is dates.Outcome.PASS:
            selected.append(one)
        else:
            missing.append(Missing(id=one, reason="outside_window"))
    excluded = None if outcomes is None else dates.count_excluded(judged)
    return Accounting(
        selected=tuple(selected), missing=tuple(missing), excluded=excluded
    )
