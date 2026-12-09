# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The three parts of a `pubchem` selection.

This module implements the `pubchem` rules of "Options of the Built-in Sources",
the `pubchem` rules of "Window, Record Sets, and Options", and the accounting by
part of "`select`" in the lock specification (`docs/spec/lock-v1.md`). ADR 0058
records the shape of the selection, ADR 0059 its source filter, and ADR 0057
the bioactivity record sets.

A `pubchem` selection has up to three parts, and at least one: whole headings,
named compounds, and assays. A heading entry selects the annotations of one
heading under a source filter and a restriction to license labels, which
intersect. A source filter keys on DSNs, which PubChem's source table resolves
from the names that a recipe and an annotation give. Each part accounts for the
IDs of its own kind, and a record set holds the union of the records that the
parts select for it, the copies of one annotation as one record.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple, cast

from .canonical import MAX_INTEGER, check_text, jcs
from .errors import fail
from .licenses import is_reserved_license
from .recipe import (
    PUBCHEM_RECORD_SETS,
    account_selection,
    normalize_aids,
    normalize_ids,
    normalize_source_filter,
    stated_parts,
)
from .records import LICENSE_ID, passes_sources
from .rules import check_window

HEADING_TYPES = frozenset({"Compound"})
"""The heading types of the `pubchem` source."""

VARIANT = " (Complete)"
"""What ends the name of the complete variant of a heading."""

BIOACTIVITY_TIERS = {
    "pubchem.bioactivities": ("exact", "forward"),
    "pubchem.bioactivity_compound_links": ("forward",),
    "pubchem.bioactivity_summaries": ("dated", "forward"),
    "pubchem.bioactivity_target_links": ("forward",),
}
"""The tiers that each bioactivity record set may have in a lock with no parent."""

_ANNOTATION_SETS = frozenset({"annotation_compound_links", "annotations"})
_BIOACTIVITY_SETS = frozenset(name.split(".")[1] for name in BIOACTIVITY_TIERS)
_BIOACTIVITY_DEFAULTS = _BIOACTIVITY_SETS - {"bioactivity_summaries"}
_ENTRY_MEMBERS = frozenset({"heading", "heading_type", "sources", "labels"})
_UPSTREAM_REASONS = ("removed", "not_found")


class UpstreamError(Exception):
    """Upstream served something from which no lock can be made.

    That is an upstream failure, which is none of the conditions of
    "Error Conditions" in the lock specification: the run ends, and no lock is
    written.
    """


class PubChemParts(NamedTuple):
    """The parts of a `pubchem` selection, as far as they feed record sets.

    Attributes:
        headings: Whether it has whole headings.
        linked_compounds: Whether the whole-heading part takes linked compounds.
        compounds: Whether it names compounds.
        compound_annotations: Whether the named-compound part has a heading
            entry or `all_headings`, and so selects annotations.
        assays: Whether it requests assays.
    """

    headings: bool
    linked_compounds: bool
    compounds: bool
    compound_annotations: bool
    assays: bool


class PubChemRequest(NamedTuple):
    """What a `pubchem` selection asks of upstream, part by part.

    Attributes:
        ids: The named compounds, canonical, or `None` without them.
        window: The window's `since` and `before`, or `None`.
        linked_compounds: The compounds that the annotations of the
            whole-heading part link, or `None` when it takes none.
        assays: The requested AIDs, canonical, or `None` without them.
        sources: The source filter of the assays in the form of a lock:
            `exclude` and `include`, each a list of DSNs or `None`.
    """

    ids: Sequence[str] | None
    window: Mapping[str, str | None] | None
    linked_compounds: Sequence[str] | None
    assays: Sequence[str] | None
    sources: Mapping[str, Sequence[str] | None]


def pubchem_feeding_fault(
    record_sets: Iterable[str], parts: PubChemParts
) -> str | None:
    """Find what breaks the rule of what the parts of a `pubchem` selection feed.

    Every selected record set is fed by a part, and every part feeds a selected
    record set. Linked compounds need `compounds`, and a named-compound part
    that selects annotations needs an annotation record set. A recipe and a
    lock share the test, and each rejects a fault with a condition of its own.

    Args:
        record_sets: The short names of the selected record sets.
        parts: The parts of the selection.

    Returns:
        What breaks the rule, or `None` when nothing does.
    """
    chosen = set(record_sets)
    if parts.linked_compounds and "compounds" not in chosen:
        return "linked_compounds is true, and the record sets leave out compounds"
    feeds: dict[str, frozenset[str]] = {}
    if parts.headings:
        linked = {"compounds"} if parts.linked_compounds else set()
        feeds["the whole-heading part"] = _ANNOTATION_SETS | linked
    if parts.compounds:
        annotated = _ANNOTATION_SETS if parts.compound_annotations else frozenset()
        feeds["the named-compound part"] = annotated | {"compounds"}
    if parts.assays:
        feeds["the bioactivity part"] = _BIOACTIVITY_SETS
    unfed = sorted(chosen.difference(*feeds.values()), key=str.encode)
    if unfed:
        return f"no part of the selection feeds the record set {unfed[0]}"
    for part, fed in feeds.items():
        if not chosen & fed:
            return f"{part} feeds none of the record sets"
    if parts.compound_annotations and not chosen & _ANNOTATION_SETS:
        return (
            "headings are asked of the named compounds, and the record sets hold"
            " no annotation record set"
        )
    return None


def pubchem_selection(
    parts: Mapping[str, object],
    registry: Mapping[str, object] | None = None,
    source_table: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, object]:
    """Normalize a `pubchem` selection as far as the recipe decides it.

    Every default is written out. Upstream decides the rest when the lock is
    made: the version and the revision of each assay, and the three `missing`
    lists. So the bioactivity part holds `requested`, the normalized AIDs, a
    member that no lock holds.

    Args:
        parts: What the recipe states, by the part names of
            `check_selection_parts`; a part that is `None` is not stated.
            `headings` and `compound_headings` are lists of heading entries,
            each with `heading` and, where stated, `heading_type`, `sources`,
            and `labels`. `ids` and `assays` are lists of ID tokens. The
            `sources` of an entry, and `assay_sources`, are source filters as a
            recipe states them, of DSNs or display names. `window` holds
            `since` and `before`.
        registry: The license registry of the run: its `version`, its
            `sha256`, and `annotation_license_ids`, the license IDs that its
            rules assign to records of `pubchem.annotations`. Only a label
            needs it.
        source_table: PubChem's source table as the run read it, each row with
            `dsn` and `name`, the display name. Only a source filter needs it.

    Returns:
        `ids`, the named compounds or `None`; `record_sets`; and `options`.

    Raises:
        LockV1Error: `recipe.invalid_selection` for parts that do not fit
            together, an unknown record set or heading type, an empty list or
            name, and two entries of one list for one heading that differ. The
            same code rejects a label that is a reserved ID in any letter case,
            one that is not a license ID, and one that its registry assigns to
            no annotation. It rejects a source filter that breaks its rules, or
            that names a source that the table holds for no source or for two.
            `recipe.invalid_id` rejects an ID outside its grammar,
            `recipe.invalid_structure` a value of the wrong type, and
            `canonical.invalid_unicode` a string with a surrogate; the window
            has the codes of `check_window`.
        ValueError: For a label that is not reserved and no registry, or a
            source filter and no source table.
    """
    given = {name: value for name, value in parts.items() if value is not None}
    stated_parts("pubchem", given)
    whole = _heading_entries(given.get("headings", []), registry, source_table)
    named = _heading_entries(given.get("compound_headings", []), registry, source_table)
    ids = None
    if "ids" in given:
        ids = normalize_ids("pubchem", _strings(given["ids"]))
    aids = None if "assays" not in given else normalize_aids(_strings(given["assays"]))
    all_headings = _flag(given.get("all_headings", False))
    linked = None
    if "linked_compounds" in given:
        linked = _flag(given["linked_compounds"])
    assay_sources = _pubchem_sources(given.get("assay_sources"), source_table)
    if all_headings and named:
        fail(
            "recipe.invalid_selection",
            "all_headings is true beside a list of heading entries",
        )
    annotated = bool(named) or all_headings
    if "record_sets" in given:
        chosen = set(_strings(given["record_sets"]))
        if not chosen <= PUBCHEM_RECORD_SETS:
            fail("recipe.invalid_selection", "pubchem has no such record set")
    else:
        chosen = set()
        if whole:
            chosen |= _ANNOTATION_SETS | (
                {"compounds"} if linked is not False else set()
            )
        if ids is not None:
            chosen |= {"compounds"} | (_ANNOTATION_SETS if annotated else set())
        if aids is not None:
            chosen |= _BIOACTIVITY_DEFAULTS
    if whole and linked is None:
        linked = "compounds" in chosen
    fault = pubchem_feeding_fault(
        chosen,
        PubChemParts(
            bool(whole), bool(linked), ids is not None, annotated, aids is not None
        ),
    )
    if fault is not None:
        fail("recipe.invalid_selection", fault)
    if "window" in given:
        _check_window(given["window"], linked=bool(linked))
    options: dict[str, object] = {
        "assays": None,
        "compounds": None,
        "headings": None,
        "registry": None,
    }
    if whole:
        options["headings"] = {"entries": whole, "linked_compounds": linked}
    if ids is not None:
        options["compounds"] = {"all_headings": all_headings, "headings": named}
    if aids is not None:
        options["assays"] = {"requested": aids, "sources": assay_sources}
    labeled = any(entry["labels"] is not None for entry in (*whole, *named))
    if labeled and registry is not None:
        # The registry that resolved the labels.
        options["registry"] = {
            "version": registry["version"],
            "sha256": registry["sha256"],
        }
    return {
        "ids": ids,
        "record_sets": sorted(chosen, key=str.encode),
        "options": options,
    }


def _heading_entries(
    values: object,
    registry: Mapping[str, object] | None,
    source_table: Sequence[Mapping[str, str]] | None,
) -> list[dict[str, object]]:
    """Normalize one list of heading entries.

    Equal entries are one, and two that share a heading and a heading type and
    differ in a restriction are rejected. The list is sorted by heading, then
    by heading type, each as bytes.
    """
    by_key: dict[tuple[str, str], dict[str, object]] = {}
    for value in _list(values):
        entry = _heading_entry(value, registry, source_table)
        key = (str(entry["heading"]), str(entry["heading_type"]))
        if by_key.setdefault(key, entry) != entry:
            fail(
                "recipe.invalid_selection",
                f"two entries of one list for the heading {key[0]!r} differ"
                " in a restriction",
            )
    return [by_key[key] for key in sorted(by_key, key=_byte_key)]


def _heading_entry(
    value: object,
    registry: Mapping[str, object] | None,
    source_table: Sequence[Mapping[str, str]] | None,
) -> dict[str, object]:
    """Normalize one heading entry, its defaults written out."""
    if not isinstance(value, Mapping) or "heading" not in value:
        fail("recipe.invalid_structure", "a heading entry states its heading")
    entry = cast("Mapping[str, object]", value)
    if not entry.keys() <= _ENTRY_MEMBERS:
        fail("recipe.invalid_structure", f"a heading entry holds {sorted(entry)}")
    heading_type = entry.get("heading_type", "Compound")
    if not isinstance(heading_type, str):
        fail("recipe.invalid_structure", "a heading type is a string")
    if heading_type not in HEADING_TYPES:
        fail(
            "recipe.invalid_selection", f"pubchem has no heading type {heading_type!r}"
        )
    labels = entry.get("labels")
    return {
        "heading": _name(entry["heading"], "heading"),
        "heading_type": heading_type,
        "labels": None if labels is None else _labels(labels, registry),
        "sources": _pubchem_sources(entry.get("sources"), source_table),
    }


def _labels(values: object, registry: Mapping[str, object] | None) -> list[str]:
    """Check the labels of an entry, then resolve them against the registry.

    A reserved ID is rejected first and by itself, with no registry; only a
    label that is not reserved is resolved.
    """
    labels = sorted({_name(value, "label") for value in _list(values)}, key=str.encode)
    if not labels:
        fail(
            "recipe.invalid_selection",
            "an empty list of labels is not the same as none stated",
        )
    for label in labels:
        if is_reserved_license(label):
            fail("recipe.invalid_selection", f"the label {label} is a reserved ID")
    for label in labels:
        if not LICENSE_ID.fullmatch(label):
            fail("recipe.invalid_selection", f"the label {label!r} is not a license ID")
    if registry is None:
        message = (
            "a label is resolved against the registry of the run, and none is given"
        )
        raise ValueError(message)
    assigned = set(cast("Iterable[str]", registry["annotation_license_ids"]))
    for label in labels:
        if label not in assigned:
            fail(
                "recipe.invalid_selection",
                f"no rule of the registry assigns the label {label} to an annotation",
            )
    return labels


def _pubchem_sources(
    value: object, source_table: Sequence[Mapping[str, str]] | None
) -> dict[str, list[str] | None]:
    """Normalize a `pubchem` source filter, whose values become DSNs."""
    if value is None:
        return {"exclude": None, "include": None}
    return normalize_source_filter(value, lambda name: _dsn(name, source_table))


def _dsn(name: object, source_table: Sequence[Mapping[str, str]] | None) -> str:
    """Resolve a DSN or a current display name to the DSN of one source.

    The empty string is no display name, so a row whose display name is empty
    is found by its DSN alone.
    """
    if not isinstance(name, str):
        fail("recipe.invalid_structure", "a source name is a string")
    check_text(name)
    if source_table is None:
        message = (
            "a source is resolved through PubChem's source table, and none is given"
        )
        raise ValueError(message)
    found = {
        row["dsn"]
        for row in source_table
        if name == row["dsn"] or (row["name"] and name == row["name"])
    }
    if not found:
        fail(
            "recipe.invalid_selection",
            f"PubChem's source table holds no source {name!r}",
        )
    if len(found) > 1:
        fail(
            "recipe.invalid_selection",
            f"PubChem's source table gives the name {name!r} to two sources",
        )
    return found.pop()


def _name(value: object, what: str) -> str:
    """Check a heading or a label, which is compared exactly and is not empty."""
    if not isinstance(value, str):
        fail("recipe.invalid_structure", f"a {what} is a string")
    if not check_text(value):
        fail("recipe.invalid_selection", f"an empty {what}")
    return value


def _check_window(value: object, *, linked: bool) -> None:
    """Check a stated window, which never stands beside linked compounds."""
    if not isinstance(value, Mapping) or not value.keys() <= {"since", "before"}:
        fail("recipe.invalid_structure", "a window holds since and before")
    if linked:
        fail(
            "recipe.invalid_selection",
            "a window is stated while linked_compounds is true",
        )
    window = cast("Mapping[str, str | None]", value)
    check_window(window.get("since"), window.get("before"))


def _list(value: object) -> list[object]:
    """Check that a recipe value is a list."""
    if not isinstance(value, list):
        fail("recipe.invalid_structure", "expected a list")
    return cast("list[object]", value)


def _strings(value: object) -> list[str]:
    """Check that a recipe value is a list of strings."""
    items = [item for item in _list(value) if isinstance(item, str)]
    if len(items) != len(_list(value)):
        fail("recipe.invalid_structure", "expected a list of strings")
    return items


def _flag(value: object) -> bool:
    """Check that a recipe value is a boolean."""
    if not isinstance(value, bool):
        fail("recipe.invalid_structure", "expected a boolean")
    return value


def _byte_key(key: tuple[str, ...]) -> tuple[bytes, ...]:
    """Order by each string's UTF-8 bytes."""
    return tuple(part.encode() for part in key)


def account_pubchem(
    request: PubChemRequest,
    upstream: Mapping[str, Mapping[str, Mapping[str, object]]],
) -> dict[str, object]:
    """Account for every ID that each part of a `pubchem` selection asks for.

    The named compounds are accounted for in `select`, the linked compounds in
    the whole-heading part, and the assays in the bioactivity part, so a
    compound and an assay with the same digits never meet in one list. An
    assay is tested by the DSN of its depositor, and one served with no DSN has
    no value. The source filter comes first: an assay that does not pass it is
    missing with the reason `excluded_source`, whatever version and revision
    upstream serves for it.

    Args:
        request: What the selection asks.
        upstream: What upstream answered, for `compounds` and for `assays`
            apart, by ID: a `status` of `returned`, `removed`, `not_found`, or
            `omitted`; with a returned compound's public date and precision,
            and a returned assay's `dsn` (`None` or empty for none), `version`,
            and `revision`.

    Returns:
        `select`, what `account_selection` gives for the named compounds;
        `headings`, the `selected` and the `missing` linked compounds; and
        `assays`, its `entries` and `missing` as the lock holds them. Each is
        `None` for a part that the selection lacks.

    Raises:
        LockV1Error: The codes of `account_selection`.
        UpstreamError: For an assay that passes the filter and is served
            without a version or a revision from 1 to 2^53 - 1.
        ValueError: For a window without named compounds or beside linked
            compounds, and an unknown upstream status.
    """
    if request.window is not None and request.ids is None:
        message = "a window tests the named compounds, and none is named"
        raise ValueError(message)
    if request.window is not None and request.linked_compounds is not None:
        message = "a window does not stand beside linked compounds"
        raise ValueError(message)
    compounds = upstream.get("compounds", {})
    select = None
    if request.ids is not None:
        select = account_selection(request.ids, compounds, request.window)
    headings = None
    if request.linked_compounds is not None:
        selected, missing = [], []
        for unit in sorted(set(request.linked_compounds), key=str.encode):
            status = _status(compounds, unit)
            if status == "returned":
                selected.append(unit)
            else:
                missing.append({"id": unit, "reason": status})
        headings = {"selected": selected, "missing": missing}
    assays = None
    if request.assays is not None:
        assays = _account_assays(
            request.assays, request.sources, upstream.get("assays", {})
        )
    return {"select": select, "headings": headings, "assays": assays}


def _account_assays(
    aids: Iterable[str],
    sources: Mapping[str, Sequence[str] | None],
    answers: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    """Resolve each requested assay into `entries` or `missing`."""
    entries, missing = [], []
    for aid in sorted(set(aids), key=str.encode):
        status = _status(answers, aid)
        if status != "returned":
            missing.append({"id": aid, "reason": status})
            continue
        answer = answers[aid]
        dsn = cast("str | None", answer.get("dsn")) or None
        if not passes_sources(sources, dsn):
            missing.append({"id": aid, "reason": "excluded_source"})
            continue
        pinned = {"version": answer.get("version"), "revision": answer.get("revision")}
        if not all(_pinnable(number) for number in pinned.values()):
            message = f"assay {aid} is served with no version and revision to pin"
            raise UpstreamError(message)
        entries.append({"aid": aid, **pinned})
    return {"entries": entries, "missing": missing}


def _pinnable(number: object) -> bool:
    """Tell whether a lock can hold a version or a revision."""
    return type(number) is int and 1 <= number <= MAX_INTEGER


def _status(answers: Mapping[str, Mapping[str, object]], unit: str) -> str:
    """Give `returned`, or the reason why upstream did not return an ID."""
    status = answers.get(unit, {"status": "not_found"})["status"]
    if status == "omitted":
        # A successful answer that leaves the ID out.
        return "not_found"
    if status != "returned" and status not in _UPSTREAM_REASONS:
        message = f"unknown upstream status {status!r}"
        raise ValueError(message)
    return str(status)


def pubchem_headings_read(
    options: Mapping[str, object],
    listed: Iterable[Mapping[str, str]],
    *,
    rebuild: bool = False,
) -> dict[str, list[dict[str, str]] | None]:
    """Find the headings whose annotations each part reads.

    Every run that reads annotations reads PubChem's list of headings, and a
    lock records none, so the list is the one of the run. A plain heading also
    reads its complete variant exactly when the list holds the variant with the
    same heading type, and an entry that names a variant reads that heading
    alone. `all_headings` reads every listed heading of the type `Compound`.
    When a lock is made from a recipe, an entry whose heading the list lacks is
    rejected. On a rebuild from a lock it reads nothing, and what PubChem has
    added or dropped since is drift.

    Args:
        options: The `headings` and `compounds` members of the options of a
            `pubchem` selection, in the form of a lock.
        listed: The headings that PubChem's list holds in the run, each with
            `heading` and `heading_type`.
        rebuild: Whether the run rebuilds from a lock, and does not make one
            from a recipe.

    Returns:
        For the whole-heading part as `headings`, and the named-compound part
        as `compounds`, the headings that it reads, each with `heading` and
        `heading_type`, sorted by both as bytes; `None` for a part that the
        options lack.

    Raises:
        LockV1Error: `recipe.invalid_selection` for an entry whose heading the
            list does not hold for its heading type, when a lock is made from a
            recipe.
    """
    known = {(item["heading"], item["heading_type"]) for item in listed}
    read: dict[str, list[dict[str, str]] | None] = {}
    for member, entries in (("headings", "entries"), ("compounds", "headings")):
        part = cast("Mapping[str, object] | None", options.get(member))
        if part is None:
            read[member] = None
            continue
        found = _reads(part[entries], known)
        if part.get("all_headings") is True:
            found |= {key for key in known if key[1] == "Compound"}
        for entry in cast("Iterable[Mapping[str, str]]", part[entries]):
            heading, heading_type = entry["heading"], entry["heading_type"]
            if (heading, heading_type) not in known and not rebuild:
                fail(
                    "recipe.invalid_selection",
                    f"PubChem lists no heading {heading!r} of the heading type"
                    f" {heading_type}",
                )
        read[member] = [
            {"heading": heading, "heading_type": heading_type}
            for heading, heading_type in sorted(found, key=_byte_key)
        ]
    return read


def pubchem_selected(
    options: Mapping[str, object],
    selected_compounds: Iterable[str] | None,
    annotations: Iterable[Mapping[str, object]],
    listed: Iterable[Mapping[str, str]],
    source_table: Iterable[Mapping[str, str]],
) -> dict[str, object]:
    """Find the annotations, the links, and the linked compounds that parts select.

    The copies of one annotation are compared first, among what the parts
    read, before any restriction applies. Copies that agree in every hashed
    value and in their license keys are one annotation that links every
    compound that a copy links, and copies that disagree are two records with
    one `_id`. The license that a registry derives from the keys is not
    compared. The whole-heading part then selects every annotation that one of
    its entries selects, with every compound link of the annotation. The
    named-compound part selects an annotation that links a selected named
    compound, with the links to the selected named compounds alone. It does so
    when one of its entries selects the annotation, or when `all_headings` is
    true and PubChem's list holds its heading for the type `Compound`. A record
    that both parts select is one record.

    An entry selects an annotation of its heading and heading type when every
    restriction that it states holds, and of the complete variant of a plain
    heading exactly when the list holds that variant with the same type. Its
    source filter tests the DSN that the source table gives the annotation's
    display name, and an annotation whose display name the table gives to no
    source, or to two, has no value. The empty string is no display name.

    Args:
        options: The `headings` and `compounds` members of the options of a
            `pubchem` selection, in the form of a lock; the whole-heading part
            needs no `missing` list.
        selected_compounds: The named compounds that are selected, or `None`
            without a named-compound part.
        annotations: Every annotation that upstream holds, each with its
            `anid`, `heading`, `heading_type`, `source_name`, the `license` that
            the registry gives it, and `cids`, the compounds that it links. Two
            with one `anid`, `heading`, and `heading_type` are two copies, and
            then each also has `hashed`, its other hashed values, and
            `license_keys`, its license keys.
        listed: The headings that PubChem's list holds, each with `heading`
            and `heading_type`.
        source_table: PubChem's source table, each row with `dsn` and `name`.

    Returns:
        `annotations`, each selected annotation as `anid`, `heading`, and
        `heading_type`; `links`, the same with `cid` for each link that the
        record set holds; and `linked_compounds`, the compounds that the
        whole-heading part takes, or `None` when it takes none. Both lists are
        sorted by heading and heading type as bytes, then by `anid`, and the
        links then by `cid` as bytes.

    Raises:
        LockV1Error: `record.duplicate_id` for two copies of one annotation
            that disagree, a fault of upstream.
    """
    known = {(item["heading"], item["heading_type"]) for item in listed}
    names: dict[str, set[str]] = {}
    for row in source_table:
        if row["name"]:
            names.setdefault(row["name"], set()).add(row["dsn"])
    whole = cast("Mapping[str, object] | None", options.get("headings"))
    named = cast("Mapping[str, object] | None", options.get("compounds"))
    chosen = set(selected_compounds or [])
    whole_reads = set() if whole is None else _reads(whole["entries"], known)
    named_reads = set()
    if named is not None:
        named_reads = _reads(named["headings"], known)
        if named["all_headings"] is True:
            named_reads |= {key for key in known if key[1] == "Compound"}
    copies: dict[tuple[str, str, int], list[Mapping[str, object]]] = {}
    for annotation in annotations:
        heading = (str(annotation["heading"]), str(annotation["heading_type"]))
        cids = set(cast("Iterable[str]", annotation["cids"]))
        if heading in whole_reads or (heading in named_reads and cids & chosen):
            key = (*heading, cast("int", annotation["anid"]))
            copies.setdefault(key, []).append(annotation)
    linked = None if whole is None or whole["linked_compounds"] is not True else set()
    records: dict[tuple[str, str, int], set[str]] = {}
    for key, group in copies.items():
        annotation = _one_annotation(key, group)
        cids = set(cast("Iterable[str]", annotation["cids"]))
        dsns = names.get(str(annotation["source_name"]), set())
        value = next(iter(dsns)) if len(dsns) == 1 else None
        if whole is not None and _selects(whole["entries"], annotation, value, known):
            records.setdefault(key, set()).update(cids)
            if linked is not None:
                linked |= cids
        if named is None or not cids & chosen:
            continue
        every = named["all_headings"] is True and key[:2] in named_reads
        if every or _selects(named["headings"], annotation, value, known):
            records.setdefault(key, set()).update(cids & chosen)
    order = sorted(records, key=lambda key: (key[0].encode(), key[1].encode(), key[2]))
    return {
        "annotations": [
            {"anid": anid, "heading": heading, "heading_type": heading_type}
            for heading, heading_type, anid in order
        ],
        "links": [
            {"anid": anid, "cid": cid, "heading": heading, "heading_type": heading_type}
            for heading, heading_type, anid in order
            for cid in sorted(records[heading, heading_type, anid], key=str.encode)
        ],
        "linked_compounds": None if linked is None else sorted(linked, key=str.encode),
    }


def _reads(entries: object, known: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Give the headings that a list of entries reads, variants included.

    An entry whose heading the list lacks reads nothing.
    """
    read = set()
    for entry in cast("Iterable[Mapping[str, object]]", entries):
        heading, heading_type = str(entry["heading"]), str(entry["heading_type"])
        if (heading, heading_type) not in known:
            continue
        read.add((heading, heading_type))
        variant = (heading + VARIANT, heading_type)
        if not heading.endswith(VARIANT) and variant in known:
            read.add(variant)
    return read


def _one_annotation(
    key: tuple[str, str, int], copies: list[Mapping[str, object]]
) -> dict[str, object]:
    """Merge the copies of one annotation, which must agree.

    Copies agree in every hashed value, `source_name` and the values of
    `hashed`, compared as canonical JSON. They agree in their license keys when
    each key of one is a key of the other, in any order, and each key compares
    as bytes in every key column. The license is not compared.
    """
    first = _agreement(copies[0])
    for copy in copies[1:]:
        if _agreement(copy) != first:
            fail(
                "record.duplicate_id",
                f"two copies of the annotation {key[2]} under {key[0]!r} disagree",
            )
    cids = set().union(*(cast("Iterable[str]", copy["cids"]) for copy in copies))
    return {**copies[0], "cids": sorted(cids, key=str.encode)}


def _agreement(copy: Mapping[str, object]) -> tuple[object, bytes, frozenset[bytes]]:
    """Give what two copies of one annotation must agree in."""
    keys = cast("Iterable[object]", copy.get("license_keys") or [])
    return (
        copy["source_name"],
        jcs(copy.get("hashed")),
        frozenset(jcs(key) for key in keys),
    )


def _selects(
    entries: object,
    annotation: Mapping[str, object],
    value: str | None,
    known: set[tuple[str, str]],
) -> bool:
    """Tell whether one of a list of heading entries selects an annotation.

    `value` is the DSN of the annotation's source, or `None` for none.
    """
    heading = (annotation["heading"], annotation["heading_type"])
    for entry in cast("Iterable[Mapping[str, object]]", entries):
        sources = cast("Mapping[str, Sequence[str] | None]", entry["sources"])
        labels = cast("Sequence[str] | None", entry["labels"])
        if (
            heading in _reads([entry], known)
            and passes_sources(sources, value)
            and (labels is None or annotation["license"] in labels)
        ):
            return True
    return False
