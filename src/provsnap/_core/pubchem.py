# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""What a `pubchem` selection reads and selects, once upstream has answered.

Implements the rules of "Options of the Built-in Sources" in the lock
specification (`docs/spec/lock-v1.md`) that need what PubChem served when a
lock is made, and the accounting by part of "`select`" in the lock
specification:

- `headings_read` checks each heading entry against PubChem's list of
  headings, and gives the headings whose pages each part reads in one run,
  complete variants included.
- `source_of_name` and `dsns_of_names` read PubChem's source table: a name
  that a recipe gives a source resolves to its DSN, and an annotation's
  `SourceName` gives the DSN that a source filter tests.
- `select_annotations` gives the annotations, the compound links, and the
  linked compounds that the parts select from the annotations upstream holds,
  with the copies of one annotation merged or rejected.
- `account_pubchem` reconciles the named compounds, the linked compounds, and
  the requested assays against what upstream answered, each in the `missing`
  list of its own part.

Each is pure: the adapter fetches, and these functions decide. Values that
PubChem served enter through `served`, so one that does not fit is an upstream
failure, as "Exit Codes" in the lock specification says. ADR 0058, A
PubChem Selection in Two Parts, gives the reasons, ADR 0035, PubChem Fetch
Paths, those of the complete variants, and ADR 0057, PubChem Bioactivities,
those of the source filter of the assays.
"""

from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Annotated, Literal

from pydantic import (
    PlainSerializer,
    PlainValidator,
    ValidationError,
    WithJsonSchema,
)

from provsnap._core import dates
from provsnap._core.canonical import MAX_INTEGER, JsonValue, canonical_json
from provsnap._core.errors import (
    DataError,
    DuplicateRecordIdError,
    InternalError,
    InvalidSelectionError,
    UpstreamError,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.model import (
    Array,
    Count,
    FrozenObject,
    Model,
    NonEmptyText,
    Text,
    ascending,
    freeze_object,
    rule_error,
    thaw_object,
    validation_message,
)
from provsnap._core.selection import (
    COMPLETE_SUFFIX,
    HEADING_TYPES,
    Accounting,
    Aid,
    AssayEntry,
    AssayMissing,
    Cid,
    CompoundsPart,
    HeadingEntry,
    LinkedMissing,
    WholeHeadings,
    account_selection,
)

PubchemStatus = Literal["returned", "removed", "not_found", "omitted"]
"""What upstream may answer for a linked compound or a requested assay."""

PUBCHEM_STATUSES = ("returned", "removed", "not_found", "omitted")
"""The values of `PubchemStatus`."""


def served[ModelT: Model](model: type[ModelT], value: object, what: str) -> ModelT:
    """Read a value that PubChem served into a model of this module.

    The value comes from bytes fetched in this run, so a value that does not
    fit is an upstream failure, with exit code 6, and never a fault of the
    recipe or a defect of provsnap.

    Args:
        model: `Heading`, `Annotation`, or `AssayAnswer`.
        value: The value, as the adapter parsed it.
        what: What the value is, for the message, such as `annotation`.

    Returns:
        The model.

    Raises:
        UpstreamError: If the value does not fit the model.
    """
    try:
        return model.model_validate(value)
    except ValidationError as error:
        problem = validation_message(error, what, inside=True)
        msg = f"PubChem served a value that provsnap cannot use: {problem}"
        raise UpstreamError(msg) from None


class Heading(Model):
    """One heading that PubChem lists, or that a part reads.

    Build one from PubChem's list of headings with `served`.

    Attributes:
        heading: The heading, exactly as PubChem spells it.
        heading_type: Its heading type, such as `Compound`.
    """

    heading: NonEmptyText
    heading_type: NonEmptyText


class HeadingsRead(Model):
    """The headings whose annotations each part of a selection reads.

    Attributes:
        headings: The headings of the whole-heading part, sorted by heading,
            then heading type, or `None` without that part.
        compounds: The headings of the named-compound part, likewise, or
            `None` without that part.
    """

    headings: Array[Heading] | None
    compounds: Array[Heading] | None

    def value(self) -> dict[str, JsonValue]:
        """Return the headings as a JSON value.

        Returns:
            `{"headings": [...] or null, "compounds": [...] or null}`, each
            heading as `{heading, heading_type}`.
        """
        return {
            "headings": _heading_values(self.headings),
            "compounds": _heading_values(self.compounds),
        }


def _heading_values(headings: Iterable[Heading] | None) -> JsonValue:
    if headings is None:
        return None
    return [{"heading": h.heading, "heading_type": h.heading_type} for h in headings]


def variant(heading: str) -> str | None:
    """Return the name of a heading's complete variant.

    Args:
        heading: A heading.

    Returns:
        The heading, one space, and `(Complete)`; or `None` when the heading
        already ends so, because a variant has no variant of its own.

    Examples:
        >>> variant("Solubility")
        'Solubility (Complete)'
    """
    return None if heading.endswith(COMPLETE_SUFFIX) else heading + COMPLETE_SUFFIX


Run = Literal["recipe", "rebuild"]
"""What a run makes: a lock from a recipe, or a rebuild from a lock."""


def headings_read(
    headings: WholeHeadings | None,
    compounds: CompoundsPart | None,
    listed: Iterable[Heading],
    run: Run = "recipe",
) -> HeadingsRead:
    """Give the headings that each part of a selection reads in one run.

    A writer reads PubChem's list of headings once in every run that reads
    annotations, and a lock records no list. A plain entry reads its complete
    variant too, exactly when the list holds it, and `all_headings` reads
    every listed heading of the heading type `Compound`. Headings and heading
    types are compared as bytes.

    A run that makes a lock from a recipe rejects an entry whose heading the
    list lacks for its heading type, so a misspelled heading never gives an
    empty selection in silence. A rebuild from a lock rejects no entry: it
    reads the list of its own run, in which an entry whose heading has
    vanished reads nothing. A heading that PubChem has added or dropped since
    the lock was made can so change what a rebuild selects, which is drift.

    Args:
        headings: The whole-heading part, or `None`.
        compounds: The named-compound part, or `None`.
        listed: The headings that PubChem lists in this run, each with its
            heading type.
        run: `recipe` or `rebuild`.

    Returns:
        The headings that each part reads.

    Raises:
        InvalidSelectionError: If PubChem lists no heading of an entry for its
            heading type, in a run that makes a lock from a recipe.
        InternalError: If `run` is neither `recipe` nor `rebuild`.
    """
    if run not in {"recipe", "rebuild"}:
        msg = f"a run is recipe or rebuild, not {run!r}"
        raise InternalError(msg)
    known = {(h.heading, h.heading_type) for h in listed}
    rejects = run == "recipe"
    whole = None
    if headings is not None:
        whole = _read(headings.entries, known, rejects=rejects)
    named = None
    if compounds is not None and compounds.all_headings:
        named = _sorted(
            Heading(heading=heading, heading_type=heading_type)
            for heading, heading_type in known
            if heading_type in HEADING_TYPES
        )
    elif compounds is not None:
        named = _read(compounds.headings, known, rejects=rejects)
    return HeadingsRead(headings=whole, compounds=named)


def _read(
    entries: Iterable[HeadingEntry],
    known: AbstractSet[tuple[str, str]],
    *,
    rejects: bool,
) -> tuple[Heading, ...]:
    read: list[Heading] = []
    for entry in entries:
        if rejects and (entry.heading, entry.heading_type) not in known:
            msg = (
                f"PubChem lists no heading {entry.heading!r} of the heading type"
                f" {entry.heading_type}"
            )
            raise InvalidSelectionError(msg)
        read.extend(
            Heading(heading=heading, heading_type=heading_type)
            for heading, heading_type in entry_headings(entry, known)
        )
    return _sorted(read)


def entry_headings(
    entry: HeadingEntry, known: AbstractSet[tuple[str, str]]
) -> frozenset[tuple[str, str]]:
    """Return the headings whose annotations a heading entry reads.

    An entry reads its own heading. A plain entry also reads its complete
    variant, exactly when PubChem's list of headings holds the variant with
    the entry's heading type; an entry that names a variant reads it alone.
    An entry whose heading the list does not hold reads nothing, as on a
    rebuild from a lock after PubChem has dropped the heading.

    Args:
        entry: The heading entry.
        known: The headings that PubChem lists, as `(heading, heading_type)`.

    Returns:
        Each heading that the entry reads, as `(heading, heading_type)`.
    """
    read = {(entry.heading, entry.heading_type)}
    if not read <= known:
        return frozenset()
    complete = variant(entry.heading)
    if complete is not None and (complete, entry.heading_type) in known:
        read.add((complete, entry.heading_type))
    return frozenset(read)


def _sorted(headings: Iterable[Heading]) -> tuple[Heading, ...]:
    # Code-point order is the byte order of the UTF-8 form.
    unique = {(h.heading, h.heading_type): h for h in headings}
    return tuple(unique[key] for key in sorted(unique))


class SourceRow(Model):
    """One row of PubChem's source table.

    Build one from the table that PubChem serves with `served`.

    Attributes:
        dsn: The name under which the source deposits, which PubChem does not
            change.
        name: The source's display name, which PubChem has changed over the
            years, and which an annotation carries as `SourceName`. It may
            be empty, and the empty string is no display name: such a row is
            found by its DSN alone.
    """

    dsn: NonEmptyText
    name: Text


def source_of_name(name: str, table: Iterable[SourceRow]) -> str:
    """Resolve a source that a recipe names to its DSN.

    A recipe may name a source by its DSN or by its current display name, so
    two names of one source are one value. A name is resolved through
    PubChem's source table, which a writer reads once in a run. The empty
    string is no display name, and no DSN is empty, so it names no source.

    Args:
        name: The name that the recipe gives.
        table: PubChem's source table.

    Returns:
        The DSN of the one source that the name names.

    Raises:
        InvalidSelectionError: If the table holds the name for no source, or
            gives it to two: as the DSN of one and the display name of
            another, or as the display name of both.
    """
    named = {row.dsn for row in table if name in _names_of(row)}
    if not named:
        msg = f"PubChem's source table holds no source {name!r}"
        raise InvalidSelectionError(msg)
    if len(named) > 1:
        msg = f"PubChem's source table gives the name {name!r} to two sources"
        raise InvalidSelectionError(msg)
    (dsn,) = named
    return dsn


def _names_of(row: SourceRow) -> set[str]:
    # The names that find a row: its DSN, and its display name unless that is
    # empty, as the empty string is no display name.
    return {row.dsn, row.name} if row.name else {row.dsn}


def dsns_of_names(table: Iterable[SourceRow]) -> dict[str, str]:
    """Map each display name of PubChem's source table to its DSN.

    An annotation carries the display name of its source. A display name that
    the table gives to two sources names no single source, so it is left out,
    as a name that the table lacks: an annotation with either has no value.
    The empty string is no display name, so it is left out too.

    Args:
        table: PubChem's source table.

    Returns:
        The DSN of each display name that names one source.
    """
    owners: dict[str, set[str]] = {}
    for row in table:
        if row.name:
            owners.setdefault(row.name, set()).add(row.dsn)
    return {name: dsns.pop() for name, dsns in owners.items() if len(dsns) == 1}


def annotation_dsn(source_name: str, dsns: Mapping[str, str]) -> str | None:
    """Give the DSN of an annotation's source, or `None` when it has none.

    An annotation carries the display name of its source, `SourceName`. Its
    DSN is the value that a source filter tests, and the value that the
    annotation's license key holds where it names a source, so both take it
    from here. A display name that the source table lacks, or gives to two
    sources, gives no DSN, and so does an empty one: the filter reads no
    value, and the key holds null.

    Args:
        source_name: The annotation's `SourceName`.
        dsns: The DSN of each display name, from `dsns_of_names`.

    Returns:
        The DSN, or `None`.

    Examples:
        >>> table = [SourceRow(dsn="11933", name="HSDB")]
        >>> annotation_dsn("HSDB", dsns_of_names(table))
        '11933'
        >>> annotation_dsn("Unlisted", dsns_of_names(table)) is None
        True
    """
    return dsns.get(source_name)


def _json_object(value: object) -> FrozenObject:
    # A JSON object as served, held frozen; its members are any JSON values.
    if type(value) is FrozenObject:
        value = thaw_object(value)
    if type(value) is not dict:
        msg = f"expected a JSON object, not {type(value).__name__}"
        raise rule_error(msg)
    return freeze_object(value)


def _hashed_values(value: object) -> FrozenObject:
    # Each value is one that the mapping gives under its column's declared
    # type: null, a scalar, or a list of scalars that holds no null.
    # Copies are compared by the canonical JSON of these values, so each
    # must have one, which a NaN, an infinity, or a lone surrogate lacks.
    hashed = _json_object(value)
    for column, member in hashed.items():
        if type(member) is tuple:
            mapped = all(
                item is not None and type(item) not in {FrozenObject, tuple}
                for item in member
            )
        else:
            mapped = type(member) is not FrozenObject
        if not mapped:
            msg = (
                f"{column}: a hashed value is null, a scalar, or a list of scalars"
                " with no null, as the mapping gives it"
            )
            raise rule_error(msg)
    try:
        canonical_json(thaw_object(hashed))
    except DataError as error:
        raise rule_error(str(error)) from None
    return hashed


def _license_key(value: object) -> FrozenObject:
    # A license key holds a string or null in each key column.
    key = _json_object(value)
    for column, member in key.items():
        if member is not None and type(member) is not str:
            msg = f"{column}: a license key holds a string or null in each column"
            raise rule_error(msg)
    return key


HashedValues = Annotated[
    FrozenObject,
    PlainValidator(_hashed_values),
    PlainSerializer(thaw_object),
    WithJsonSchema({"type": "object"}),
]
"""The hashed values of an annotation's record by column, other than its
identity and its source, which copies hold apart, and its links, which are
records of their own.

Each is the value of the record object: the value that "The Mapping" and
"Schema-Declared Typing" in the lock specification give under the declared
type of its column, and never the value as upstream spells it. So the source
text `1.20` of a `float64` column is `1.2`. `records.record_object` maps a
record, and `values.convert_source_value` and `values.canonical_value` one
value."""

LicenseKey = Annotated[
    FrozenObject,
    PlainValidator(_license_key),
    PlainSerializer(thaw_object),
    WithJsonSchema(
        {"type": "object", "additionalProperties": {"type": ["string", "null"]}}
    ),
]
"""One license key of a record: a string or null for each key column."""


class Annotation(Model):
    """One annotation as PubChem serves it under one heading.

    Build one from what PubChem served with `served`. Each compound that it
    links is a compound ID in canonical form.

    Attributes:
        anid: PubChem's annotation ID, `ANID`.
        heading: The heading it is served under.
        heading_type: That heading's type.
        source_name: The display name of its source, `SourceName`.
        license: The license ID that the registry's rules give it.
        cids: The compounds it links.
        hashed: The other hashed values of its record, by column, each as
            the mapping gives it under its column's type (`HashedValues`).
        license_keys: The license keys of its record, in any order. Where a
            key names the source, it holds the DSN that `annotation_dsn`
            gives, or null.
    """

    anid: Count
    heading: NonEmptyText
    heading_type: NonEmptyText
    source_name: Text
    license: NonEmptyText
    cids: Array[Cid]
    hashed: HashedValues
    license_keys: Array[LicenseKey]

    def agrees_with(self, other: "Annotation") -> bool:
        """Tell whether two copies of one annotation are one record.

        Copies agree in their source and in every other hashed value, which
        are compared by their canonical JSON. Every JSON number is a binary64
        value, so `1` and `1.0` agree, while `true` and `1` do not. Copies
        agree in their license keys when every key of each is a key of the
        other, in any order. Two keys are the same when each key column holds
        null in both or strings that are equal as bytes, with no trimming.
        The license that a registry derives from the keys is not compared,
        and nor are the links, which the copies may split between them.

        Args:
            other: Another copy of the same annotation.

        Returns:
            Whether the two agree.
        """
        return (
            self.source_name == other.source_name
            and _canonical(self.hashed) == _canonical(other.hashed)
            and set(self.license_keys) == set(other.license_keys)
        )


def _canonical(hashed: FrozenObject) -> bytes:
    # Every hashed value has canonical JSON, which `_hashed_values` checks.
    return canonical_json(thaw_object(hashed))


class Upstream(Model):
    """What PubChem lists, read once in a run, that decides what the parts select.

    Attributes:
        headings: PubChem's list of headings, each with its heading type.
        sources: PubChem's source table.
    """

    headings: Array[Heading]
    sources: Array[SourceRow]


class SelectedAnnotations(Model):
    """What the parts of a `pubchem` selection select from the annotations served.

    Attributes:
        annotations: The selected annotations, each once, as `(heading,
            heading_type, anid)`, in the order of `value`.
        links: The compound links of the selected annotations, as `(heading,
            heading_type, anid, cid)`.
        linked_compounds: The compounds that the whole-heading part takes,
            sorted, or `None` when it takes none.
    """

    annotations: Array[tuple[str, str, int]]
    links: Array[tuple[str, str, int, str]]
    linked_compounds: Array[str] | None

    def value(self) -> dict[str, JsonValue]:
        """Return the selection as a JSON value.

        Returns:
            `{"annotations": [{anid, heading, heading_type}], "links":
            [{anid, heading, heading_type, cid}], "linked_compounds": [...]
            or null}`.
        """
        annotations: list[JsonValue] = [
            {"anid": anid, "heading": heading, "heading_type": heading_type}
            for heading, heading_type, anid in self.annotations
        ]
        links: list[JsonValue] = [
            {"anid": anid, "heading": heading, "heading_type": heading_type, "cid": cid}
            for heading, heading_type, anid, cid in self.links
        ]
        linked = self.linked_compounds
        return {
            "annotations": annotations,
            "links": links,
            "linked_compounds": None if linked is None else list(linked),
        }


def entry_selects(
    entry: HeadingEntry,
    annotation: Annotation,
    known: AbstractSet[tuple[str, str]],
    dsns: Mapping[str, str],
) -> bool:
    """Tell whether a heading entry selects an annotation.

    The entry selects an annotation under a heading that it reads, by
    `entry_headings`, when every restriction that it states holds; the
    restrictions bind the complete variant too. The source filter tests the
    DSN that the source table gives the annotation's source name, and an
    annotation whose name gives no DSN has no value. A label holds when the
    license that the registry gives the annotation is in the list. Strings
    are compared as bytes.

    Args:
        entry: The heading entry.
        annotation: An annotation that upstream holds.
        known: The headings that PubChem lists, as `(heading, heading_type)`.
        dsns: The DSN of each display name, from `dsns_of_names`.

    Returns:
        Whether the entry selects it.
    """
    key = (annotation.heading, annotation.heading_type)
    reads = key in entry_headings(entry, known)
    return reads and _restrictions_hold(entry, annotation, dsns)


def _restrictions_hold(
    entry: HeadingEntry, annotation: Annotation, dsns: Mapping[str, str]
) -> bool:
    dsn = annotation_dsn(annotation.source_name, dsns)
    return entry.sources.passes(dsn) and (
        entry.labels is None or annotation.license in entry.labels
    )


def _readers(
    entries: Iterable[HeadingEntry], known: AbstractSet[tuple[str, str]]
) -> dict[tuple[str, str], list[HeadingEntry]]:
    # Each heading that an entry reads, with the entries that read it, so that
    # an annotation meets only the entries of its own heading.
    readers: dict[tuple[str, str], list[HeadingEntry]] = {}
    for entry in entries:
        for key in entry_headings(entry, known):
            readers.setdefault(key, []).append(entry)
    return readers


def select_annotations(
    headings: WholeHeadings | None,
    compounds: CompoundsPart | None,
    selected: Iterable[str] | None,
    annotations: Iterable[Annotation],
    upstream: Upstream,
) -> SelectedAnnotations:
    """Select annotations, their compound links, and the linked compounds.

    The whole-heading part selects every annotation that one of its entries
    selects, with every compound link. The named-compound part selects an
    annotation that links a selected named compound and that one of its
    entries selects, with the links to the selected named compounds alone.
    With `all_headings`, it reads every listed heading of the heading type
    `Compound`. A record set holds the union, and one annotation once: one
    that both parts select has every link. The linked compounds are those that
    the annotations of the whole-heading part link, when it takes them.
    PubChem's list of headings decides which headings a part reads, and its
    source table the DSN that a source filter tests.

    Upstream may serve one annotation more than once, as each named
    compound's record does for an annotation that links two of them. Copies
    are compared before any restriction applies, among the copies that the
    parts read. The whole-heading part reads every copy under its headings.
    The named-compound part reads a copy under its headings only when that
    copy links a selected named compound. Copies that agree, by
    `Annotation.agrees_with`, are one annotation, with the links of all of
    them, and copies that disagree are two records with one `_id`.

    Args:
        headings: The whole-heading part, or `None`.
        compounds: The named-compound part, or `None`.
        selected: The named compounds that are selected, or `None` without a
            named-compound part.
        annotations: Every annotation that upstream holds under the headings
            that the parts read, each copy as served.
        upstream: PubChem's list of headings and its source table.

    Returns:
        The selected annotations and links, sorted by heading, heading type,
        and `ANID`, then by compound ID in byte order.

    Raises:
        DuplicateRecordIdError: If two copies of one annotation that a part
            reads disagree. The copies are bytes that upstream served, so
            the caller maps the error with `Origin.UPSTREAM`, and
            `exit_code` gives 6.
    """
    known = frozenset((h.heading, h.heading_type) for h in upstream.headings)
    dsns = dsns_of_names(upstream.sources)
    whole_readers = _readers(() if headings is None else headings.entries, known)
    named_readers = _readers(() if compounds is None else compounds.headings, known)
    named_reads: AbstractSet[tuple[str, str]] = named_readers.keys()
    if compounds is not None and compounds.all_headings:
        named_reads = {key for key in known if key[1] in HEADING_TYPES}
    named = set(selected or ())
    read = _copies(
        annotation
        for annotation in annotations
        if (key := (annotation.heading, annotation.heading_type)) in whole_readers
        or (key in named_reads and named.intersection(annotation.cids))
    )
    chosen: dict[tuple[str, str, int], set[str]] = {}
    whole: set[str] = set()
    for key, annotation in read.items():
        heading = key[:2]
        whole_entries = whole_readers.get(heading, ())
        if any(_restrictions_hold(e, annotation, dsns) for e in whole_entries):
            chosen.setdefault(key, set()).update(annotation.cids)
            whole.update(annotation.cids)
        if compounds is None:
            continue
        if heading not in named_reads:
            continue
        reads = compounds.all_headings or any(
            _restrictions_hold(e, annotation, dsns) for e in named_readers[heading]
        )
        links = named.intersection(annotation.cids)
        if reads and links:
            chosen.setdefault(key, set()).update(links)
    ordered = sorted(chosen)
    linked = None
    if headings is not None and headings.linked_compounds:
        linked = tuple(sorted(whole))
    return SelectedAnnotations(
        annotations=tuple(ordered),
        links=tuple((*key, cid) for key in ordered for cid in sorted(chosen[key])),
        linked_compounds=linked,
    )


def _copies(
    annotations: Iterable[Annotation],
) -> dict[tuple[str, str, int], Annotation]:
    # One annotation per identity, with the links of every copy, when every
    # copy agrees with the first, by `Annotation.agrees_with`.
    merged: dict[tuple[str, str, int], Annotation] = {}
    for annotation in annotations:
        key = (annotation.heading, annotation.heading_type, annotation.anid)
        first = merged.setdefault(key, annotation)
        if not first.agrees_with(annotation):
            msg = (
                f"two copies of the annotation {annotation.anid} under"
                f" {annotation.heading!r} disagree"
            )
            raise DuplicateRecordIdError(msg)
        cids = sorted({*first.cids, *annotation.cids})
        merged[key] = first.model_copy(update={"cids": tuple(cids)})
    return merged


class AssayAnswer(Model):
    """What upstream answered for one requested assay.

    Build one from what PubChem served with `served`.

    Attributes:
        status: `returned`, `removed`, `not_found`, or `omitted`.
        dsn: The DSN that the assay's description gives for its depositor,
            for a returned assay, or `None` when it gives none.
        version: The assay's version, for a returned assay.
        revision: The assay's revision, for a returned assay, or `None` when
            upstream served none.
    """

    status: PubchemStatus
    dsn: str | None = None
    version: int | None = None
    revision: int | None = None


class PartAccounting(Model):
    """The accounting of the linked compounds of a whole-heading part.

    Attributes:
        selected: The linked compounds that upstream returned, sorted.
        missing: The linked compounds that are not selected, sorted by ID.
    """

    selected: Array[str]
    missing: Annotated[Array[LinkedMissing], ascending(lambda m: m.id, "by id")]


class AssayAccounting(Model):
    """The accounting of the requested assays of a bioactivity part.

    Attributes:
        entries: The assays that are read, with their pins, sorted by AID.
        missing: The requested assays that are not read, sorted by ID.
    """

    entries: Array[AssayEntry]
    missing: Array[AssayMissing]


class PubchemAccounting(Model):
    """The accounting of every part of a `pubchem` selection.

    Attributes:
        select: The named compounds, for `select.missing`, or `None`
            without them.
        headings: The linked compounds, for `options.headings.missing`, or
            `None` when no linked compound is taken.
        assays: The requested assays, for `options.assays`, or `None`
            without them.
    """

    select: Accounting | None
    headings: PartAccounting | None
    assays: AssayAccounting | None

    def value(self) -> dict[str, JsonValue]:
        """Return the accounting as a JSON value.

        Returns:
            `{"select": ..., "headings": {selected, missing}, "assays":
            {entries, missing}}`, with null for a part that is not
            accounted.
        """
        headings: JsonValue = None
        if self.headings is not None:
            headings = {
                "selected": list(self.headings.selected),
                "missing": [_missing(m) for m in self.headings.missing],
            }
        assays: JsonValue = None
        if self.assays is not None:
            assays = {
                "entries": [
                    {"aid": e.aid, "version": e.version, "revision": e.revision}
                    for e in self.assays.entries
                ],
                "missing": [_missing(m) for m in self.assays.missing],
            }
        return {
            "select": None if self.select is None else self.select.value(),
            "headings": headings,
            "assays": assays,
        }


def _missing(entry: LinkedMissing | AssayMissing) -> JsonValue:
    return {"id": entry.id, "reason": entry.reason}


class PubchemRequest(Model):
    """What a `pubchem` selection asks upstream about, for its accounting.

    Attributes:
        ids: The named compounds, or `None` without them.
        linked: The compounds that the annotations of the whole-heading part
            link, or `None` when the part takes no linked compound.
        assays: The requested assays, or `None` without them.
        sources: The source filter of the assays.
    """

    ids: Array[Cid] | None
    linked: Array[Cid] | None
    assays: Array[Aid] | None
    sources: SourceFilter


def account_pubchem(
    request: PubchemRequest,
    compounds: Mapping[str, str],
    outcomes: Mapping[str, dates.Outcome] | None,
    assays: Mapping[str, AssayAnswer],
) -> PubchemAccounting:
    """Reconcile every ID that a `pubchem` selection requested or discovered.

    Each part accounts for its own IDs, in its own `missing` list. The named
    compounds are reconciled by `account_selection`, against the window when
    the selection has one. A linked compound that upstream does not return is
    `removed`, or `not_found` when an otherwise successful answer leaves it
    out. A returned assay whose DSN does not pass the source filter is
    `excluded_source`, whatever version it has; any other returned assay is
    read at the version and the revision that upstream served. A compound has
    one answer, so a compound that is both named and linked has one reason in
    both lists.

    Args:
        request: The named compounds, the linked compounds, the assays, and
            the source filter.
        compounds: For each named or linked compound, one of `STATUSES`.
        outcomes: For each returned named compound, its outcome against the
            window; `None` when the selection has no window.
        assays: For each requested assay, what upstream answered.

    Returns:
        The accounting of each part.

    Raises:
        InternalError: If an ID has no answer, or an answer is not one that
            upstream can give, or a window stands beside linked compounds.
        UpstreamError: If upstream served an assay without a version and a
            revision from 1 to 2^53 - 1, which cannot be pinned.
    """
    if outcomes is not None and request.linked is not None:
        msg = "a window never stands beside linked compounds"
        raise InternalError(msg)
    select = None
    if request.ids is not None:
        select = account_selection(request.ids, compounds, outcomes)
    headings = None
    if request.linked is not None:
        headings = _account_linked(request.linked, compounds)
    accounted = None
    if request.assays is not None:
        accounted = _account_assays(request.assays, request.sources, assays)
    return PubchemAccounting(select=select, headings=headings, assays=accounted)


def _status(one: str, status: object) -> str:
    if status not in PUBCHEM_STATUSES:
        msg = f"{one}: {status!r} is not what upstream can answer here"
        raise InternalError(msg)
    return str(status)


def _account_linked(
    linked: Sequence[str], compounds: Mapping[str, str]
) -> PartAccounting:
    selected: list[str] = []
    missing: list[LinkedMissing] = []
    for one in sorted(set(linked)):
        status = _status(one, compounds.get(one))
        if status == "returned":
            selected.append(one)
        else:
            reason = "removed" if status == "removed" else "not_found"
            missing.append(LinkedMissing(id=one, reason=reason))
    return PartAccounting(selected=tuple(selected), missing=tuple(missing))


def _account_assays(
    requested: Sequence[str],
    sources: SourceFilter,
    answers: Mapping[str, AssayAnswer],
) -> AssayAccounting:
    entries: list[AssayEntry] = []
    missing: list[AssayMissing] = []
    for aid in sorted(set(requested)):
        answer = answers.get(aid)
        if answer is None:
            msg = f"{aid}: upstream gave no answer about this assay"
            raise InternalError(msg)
        if answer.status != "returned":
            reason = "removed" if answer.status == "removed" else "not_found"
            missing.append(AssayMissing(id=aid, reason=reason))
        elif not sources.passes(answer.dsn):
            missing.append(AssayMissing(id=aid, reason="excluded_source"))
        else:
            entries.append(_pinned(aid, answer))
    return AssayAccounting(entries=tuple(entries), missing=tuple(missing))


def _pinned(aid: str, answer: AssayAnswer) -> AssayEntry:
    version, revision = answer.version, answer.revision
    if version is None or revision is None or not _pinnable(version, revision):
        msg = (
            f"PubChem served the assay {aid} without a version and a revision from"
            " 1 to 2^53 - 1, so it cannot be pinned"
        )
        raise UpstreamError(msg)
    return AssayEntry(aid=aid, version=version, revision=revision)


def _pinnable(version: int, revision: int) -> bool:
    return 1 <= version <= MAX_INTEGER and 1 <= revision <= MAX_INTEGER
