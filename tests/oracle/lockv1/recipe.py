# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Recipe normalization, and the accounting of a selection.

This module implements "Recipe Normalization", "`select`", and "The Window" in
the lock specification (`docs/spec/lock-v1.md`). It also implements the
`chembl` rule of "Options of the Built-in Sources" in the lock specification by
which a source filter tests each row of a query before the window does. ADR 0024
records why the lock holds the normalized selection, and ADR 0059 why the
sources whose records name a contributor take one source filter.

These rules turn what a recipe states, and what upstream answered, into the
members of `content`. A verifier needs them to check a lock against the
recipe that made it, and the vectors exercise each one.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import cast

from .canonical import (
    ascii_lower,
    ascii_upper,
    check_text,
    in_domain,
    parse_date,
    text_from_file,
)
from .errors import fail
from .records import ID_PREFIX, passes_query_sources, query_standard_values
from .rules import interval, outcome
from .toml_1_0 import read_toml_1_0

RECIPE_NAME = ID_PREFIX
"""The pattern of a recipe's name, and of an `id_prefix`."""

VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
"""The pattern of a recipe's version, and of a registry's."""

RELEASE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}")
"""The pattern of a release identifier."""

RCSB_RECORD_SETS = frozenset(
    {
        "assemblies",
        "binding_affinities",
        "citations",
        "entries",
        "files",
        "ligands",
        "nonpolymer_instances",
        "polymer_entities",
        "polymer_instances",
    }
)
"""The record sets of the `rcsb` source."""

RCSB_FILE_KINDS = frozenset(
    {
        "assembly_mmcif",
        "bcif",
        "ccd_cif",
        "mmcif",
        "sf_cif",
        "validation_cif",
        "validation_xml",
    }
)
"""The file kinds of the `rcsb` source."""

PUBCHEM_RECORD_SETS = frozenset(
    {
        "annotation_compound_links",
        "annotations",
        "bioactivities",
        "bioactivity_compound_links",
        "bioactivity_summaries",
        "bioactivity_target_links",
        "compounds",
    }
)
"""The record sets of the `pubchem` source."""

BUILT_IN_SOURCES = ("chembl", "pubchem", "rcsb")
"""The three sources of provsnap 0.1."""

MAX_RECIPE_BYTES = 64 * 2**20
"""The size cap of a recipe file, which is the size cap of a lockfile."""

_PARTS: dict[str, tuple[frozenset[str], frozenset[str], dict[str, str]]] = {
    # What each built-in selection takes; the parts of which it needs at least
    # one; and the part that a stated part needs beside it.
    "rcsb": (
        frozenset(
            {
                "ids",
                "window",
                "record_sets",
                "files",
                "results_content_type",
                "search",
                "sources",
            }
        ),
        frozenset(),
        {},
    ),
    "pubchem": (
        frozenset(
            {
                "headings",
                "ids",
                "compound_headings",
                "all_headings",
                "linked_compounds",
                "assays",
                "assay_sources",
                "window",
                "record_sets",
            }
        ),
        frozenset({"headings", "ids", "assays"}),
        {
            "compound_headings": "ids",
            "all_headings": "ids",
            "linked_compounds": "headings",
            "assay_sources": "assays",
            "window": "ids",
        },
    ),
    "chembl": (frozenset({"window", "queries"}), frozenset({"queries"}), {}),
}
_QUERY_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAY_BE_EMPTY = frozenset({"files", "headings", "compound_headings"})
_WHITESPACE = " \t\n\r\x0c\x0b"
_PDB_EXTENDED = re.compile(r"[Pp][Dd][Bb]_[0-9A-Za-z]{8}")
_CSM_ID = re.compile(r"([Aa][Ff]|[Mm][Aa])_[0-9A-Za-z_-]{4,64}")
_CID = re.compile(r"0*[1-9][0-9]*")
_UPSTREAM_REASONS = ("removed", "not_found", "after_pin")
_DIGITS = re.compile(r"[0-9]+")


def recipe_identity(name: object, version: object) -> dict[str, str]:
    """Check a recipe's name and version.

    Args:
        name: The recipe's name.
        version: The recipe's version, as written.

    Returns:
        `content.name` and `content.version`, unchanged.

    Raises:
        LockV1Error: `recipe.invalid_structure` for a name or version that is not a
            string, and `recipe.invalid_name` for one that breaks its pattern.
    """
    if not isinstance(name, str):
        fail("recipe.invalid_structure", "name is a string")
    if not isinstance(version, str):
        fail("recipe.invalid_structure", "version is a string")
    if not RECIPE_NAME.fullmatch(name):
        fail("recipe.invalid_name", f"name {name!r}")
    if not VERSION.fullmatch(version):
        fail("recipe.invalid_name", f"version {version!r}")
    return {"name": name, "version": version}


def read_recipe_file(data: bytes) -> dict[str, str]:
    """Read a recipe file, and the two members of it that this document names.

    A recipe is TOML 1.0.0 text in UTF-8, read first as TOML and then against
    the recipe model. The rest of the recipe model belongs to provsnap, so of it
    only `name` and `version` are checked here. The size of the file is tested
    first, on its bytes and before they are decoded, so a file over the cap has
    that condition whatever else is wrong with it. The cap is on the recipe file
    alone, and not on a file that the recipe names.

    Args:
        data: The recipe file's bytes.

    Returns:
        `content.name` and `content.version`.

    Raises:
        LockV1Error: `recipe.too_large` for a file of more than 64 MiB;
            `canonical.invalid_unicode` for bytes that are not UTF-8 or that start
            with a byte-order mark; `recipe.invalid_structure` for text that is not
            TOML 1.0.0, and for a name or version that is absent or not a string;
            and `recipe.invalid_name` for one that breaks its pattern.
    """
    if len(data) > MAX_RECIPE_BYTES:
        fail("recipe.too_large", f"{len(data)} bytes")
    recipe = read_toml_1_0(text_from_file(data))
    for member in ("name", "version"):
        if member not in recipe:
            fail("recipe.invalid_structure", f"{member} is absent")
    return recipe_identity(recipe["name"], recipe["version"])


def source_order(source_ids: Sequence[str]) -> list[str]:
    """Order a recipe's sources by ID, which must not repeat.

    Args:
        source_ids: The IDs of the recipe's sources, in the recipe's order.

    Returns:
        The IDs in byte order, as `content.sources` holds them.

    Raises:
        LockV1Error: `recipe.duplicate_source` for an ID that occurs twice.
    """
    if len(set(source_ids)) != len(source_ids):
        fail("recipe.duplicate_source", "a source ID occurs twice")
    return sorted(source_ids, key=str.encode)


def canonical_id(source: str, token: str) -> str:
    """Canonicalize one selection ID token.

    The grammars and canonical forms are those of "Identifiers" in the lock
    specification.

    Args:
        source: `rcsb` or `pubchem`.
        token: The token as the recipe wrote it.

    Returns:
        The ID in its source's canonical form.

    Raises:
        LockV1Error: `recipe.invalid_id` for a token outside its source's grammar or
            range.
    """
    if source == "rcsb" and _PDB_EXTENDED.fullmatch(token):
        return ascii_lower(token)
    if source == "rcsb" and _CSM_ID.fullmatch(token):
        return ascii_upper(token)
    if source == "pubchem" and _CID.fullmatch(token):
        digits = token.lstrip("0")
        if in_domain(digits):
            return digits
    fail("recipe.invalid_id", repr(token))


def normalize_ids(source: str, tokens: Iterable[str]) -> list[str]:
    """Canonicalize, deduplicate, and sort an ID list.

    Args:
        source: `rcsb` or `pubchem`.
        tokens: The tokens in the recipe's order.

    Returns:
        The canonical IDs, unique, in byte order.

    Raises:
        LockV1Error: `recipe.invalid_selection` for a list with no token, and
            `recipe.invalid_id` for a token outside its source's grammar or range.
    """
    ids = {canonical_id(source, token) for token in tokens}
    if not ids:
        # An empty list is never read as no list.
        fail("recipe.invalid_selection", "an ID list holds at least one ID")
    return sorted(ids, key=str.encode)


def normalize_aids(tokens: Iterable[str]) -> list[str]:
    """Canonicalize, deduplicate, and sort a list of PubChem assay IDs.

    An AID has the grammar and the canonical form of a compound ID, so `1000.2`
    names no assay: a recipe states no version. The list is not the ID list of
    the selection, and no rule compares an AID with a compound ID.

    Args:
        tokens: The AIDs in the recipe's order.

    Returns:
        The canonical AIDs, unique, in byte order.

    Raises:
        LockV1Error: `recipe.invalid_selection` for a list with no AID, and
            `recipe.invalid_id` for a token outside the grammar or range.
    """
    return normalize_ids("pubchem", tokens)


def check_id_file(data: bytes) -> str:
    """Read an ID file that a recipe names, which holds at least one ID.

    How the tokens of the file are separated belongs to the recipe model. A
    file that holds nothing but the six ASCII whitespace characters (space,
    tab, line feed, carriage return, form feed, and vertical tab) holds no ID,
    however they are separated.

    Args:
        data: The file's bytes.

    Returns:
        The file's text, unchanged.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for bytes that are not UTF-8 or
            that start with a byte-order mark, and `recipe.invalid_selection` for
            a file that holds no ID.
    """
    text = text_from_file(data)
    if not text.strip(_WHITESPACE):
        fail("recipe.invalid_selection", "the ID file holds no ID")
    return text


def resolve_pin(
    as_of: str | None,
    release: str | None,
    releases: Sequence[Mapping[str, str]] | None,
) -> dict[str, object]:
    """Build a source's pin from what the recipe states.

    Args:
        as_of: The recipe's as-of date, or `None`.
        release: The recipe's release, or `None`.
        releases: The releases upstream reports, each with `release` and
            `date`; `None` for a source without releases.

    Returns:
        The `pin` object: its `kind`, `as_of`, and `release`.

    Raises:
        LockV1Error: `recipe.invalid_pin` for an `as_of` and `release` that do not
            fit the source or its releases, and `date.invalid` for an `as_of` that
            is not a date string.
    """
    if releases is None:
        if as_of is not None or release is not None:
            fail("recipe.invalid_pin", "a source without releases takes neither")
        return {"kind": "rolling", "as_of": None, "release": None}
    if (as_of is None) == (release is None):
        fail("recipe.invalid_pin", "a source with releases takes one of as_of, release")
    if release is not None:
        if not RELEASE.fullmatch(release):
            fail("recipe.invalid_pin", f"release {release!r}")
        if release not in {item["release"] for item in releases}:
            fail("recipe.invalid_pin", f"release {release!r} is not one upstream lists")
        return {"kind": "release", "as_of": None, "release": release}
    day = parse_date(as_of)
    # Of two releases on one date, the identifier last in byte order wins.
    dated = sorted(
        (parse_date(item["date"]), item["release"].encode(), item["release"])
        for item in releases
    )
    if not dated or day < dated[0][0]:
        fail("recipe.invalid_pin", "as_of is earlier than the first release")
    if day > dated[-1][0]:
        fail("recipe.invalid_pin", "as_of is later than the newest release")
    resolved = [name for released, _, name in dated if released <= day][-1]
    return {"kind": "as_of", "as_of": as_of, "release": resolved}


def rcsb_selection(
    record_sets: Sequence[str] | None, files: Sequence[str] | None
) -> dict[str, object]:
    """Normalize an `rcsb` selection, defaults written out.

    Args:
        record_sets: The record sets the recipe states, or `None`.
        files: The file kinds the recipe states, or `None`.

    Returns:
        `record_sets` and `options`.

    Raises:
        LockV1Error: `recipe.invalid_selection` for an unknown record set or file
            kind, an empty list of record sets, or file kinds without the `files`
            record set.
    """
    # An empty list states no kinds, as an absent one does.
    kinds_stated = bool(files)
    if any(kind not in RCSB_FILE_KINDS for kind in files or []):
        fail("recipe.invalid_selection", "unknown file kind")
    chosen = _record_sets(record_sets, RCSB_RECORD_SETS)
    if chosen is None:
        chosen = {"entries", "ligands", "polymer_entities"} | (
            {"files"} if kinds_stated else set()
        )
    if kinds_stated and "files" not in chosen:
        fail("recipe.invalid_selection", "file kinds are stated without files")
    kinds = sorted(set(files or ["mmcif"])) if "files" in chosen else []
    return {
        "record_sets": sorted(chosen),
        "options": {
            "files": kinds,
            "return_type": "entry",
            "results_content_type": ["experimental"],
            "sources": {"exclude": None, "include": None},
            "filters": None,
            "similarity": None,
            "query": None,
        },
    }


def _record_sets(
    stated: Sequence[str] | None, known: frozenset[str]
) -> set[str] | None:
    """Check the record sets a recipe states."""
    if stated is None:
        return None
    if not stated or not set(stated) <= known:
        fail("recipe.invalid_selection", "an unknown record set, or none")
    return set(stated)


def stated_parts(source: str, selection: Mapping[str, object]) -> list[str]:
    """Find the parts that a selection states, and check them.

    An empty list of file kinds or of heading entries states nothing, on every
    source, the same as leaving it out. No other list may be empty: leaving out
    an ID list means discovery, or a selection without that part, and leaving
    out the record sets means the defaults, so an empty one would mean
    something else.

    Args:
        source: The source ID that the recipe names.
        selection: What the recipe holds for each part of the selection that
            it gives, by the part names of `check_selection_parts`.

    Returns:
        The parts that the selection states, sorted.

    Raises:
        LockV1Error: `recipe.invalid_selection` for another empty list, and the
            codes of `check_selection_parts`.
    """
    stated = []
    for part, value in selection.items():
        if isinstance(value, list) and not value:
            if part not in _MAY_BE_EMPTY:
                fail(
                    "recipe.invalid_selection",
                    f"an empty list of {part} is not the same as none stated",
                )
            continue
        stated.append(part)
    check_selection_parts(source, stated)
    return sorted(stated, key=str.encode)


def check_selection_parts(
    source: str,
    parts: Iterable[str],
    known_sources: Iterable[str] = BUILT_IN_SOURCES,
) -> None:
    """Check that a recipe's source has an adapter and states the right parts.

    The parts that a source's selection takes and needs are fixed for the
    built-in sources; any other source's adapter fixes its own. A `pubchem`
    selection needs whole headings, named compounds, or assays. Some of its
    parts need another beside them. Headings or `all_headings` of named
    compounds, and a window, need named compounds; `linked_compounds` needs
    whole headings; and a source filter of the assays needs assays. No
    built-in source takes a source filter for its whole selection.

    Args:
        source: The source ID that the recipe names.
        parts: The parts its selection states: `ids`, `window`,
            `record_sets`, `files`, `headings`, or `queries`; and of a
            `pubchem` selection also `compound_headings`, `all_headings`,
            `linked_compounds`, `assays`, and `assay_sources`.
        known_sources: The source IDs that the tool has an adapter for.

    Raises:
        LockV1Error: `recipe.invalid_structure` for a source ID that is not a
            string, `lock.unknown_source` for a source with no adapter, and
            `recipe.invalid_selection` for a part that the source does not take,
            or a needed part that is not stated.
    """
    if not isinstance(source, str):
        fail("recipe.invalid_structure", "a source ID is a string")
    if source not in set(known_sources):
        fail("lock.unknown_source", repr(source))
    if source not in _PARTS:
        return
    takes, needs, beside = _PARTS[source]
    stated = set()
    for part in parts:
        if not isinstance(part, str) or part not in takes:
            fail("recipe.invalid_selection", f"a {source} selection takes no {part}")
        stated.add(part)
    if needs and not needs & stated:
        wanted = " or ".join(sorted(needs))
        fail("recipe.invalid_selection", f"a {source} selection needs {wanted}")
    for part in sorted(stated & beside.keys()):
        if beside[part] not in stated:
            fail(
                "recipe.invalid_selection",
                f"a {source} selection that states {part} needs {beside[part]}",
            )


def check_query_name(name: str) -> str:
    """Check the name of a declared query.

    Args:
        name: The name, which is the short name of its record set.

    Returns:
        The name, unchanged.

    Raises:
        LockV1Error: `recipe.invalid_structure` for a name that is not a string, and
            `recipe.invalid_selection` for one that breaks its pattern.
    """
    if not isinstance(name, str):
        fail("recipe.invalid_structure", "a query's name is a string")
    if not _QUERY_NAME.fullmatch(name):
        fail("recipe.invalid_selection", f"query name {name!r}")
    return name


def recipe_query_text(sql: str | None, sql_file: bytes | None) -> str:
    """Give a query's text, from the recipe or from the file it names.

    Args:
        sql: The text that the recipe's `sql` gives, or `None`.
        sql_file: The bytes of the file that `sql_file` names, or `None`.

    Returns:
        The `sql` member of `content`: the text exactly as supplied.

    Raises:
        LockV1Error: `recipe.invalid_selection` for a query that gives both or
            neither, and for an empty text; `recipe.invalid_structure` for a
            `sql` that is not a string; and `canonical.invalid_unicode` for text
            with a surrogate, or a file that is not UTF-8 or starts with a
            byte-order mark.
    """
    if (sql is None) == (sql_file is None):
        fail(
            "recipe.invalid_selection",
            "a query gives exactly one of its text and a file",
        )
    if sql_file is not None:
        text = text_from_file(sql_file)
    elif isinstance(sql, str):
        text = check_text(sql)
    else:
        fail("recipe.invalid_structure", "sql is a string")
    if not text:
        fail("recipe.invalid_selection", "an empty query")
    return text


def query_key(key: Sequence[str], columns: Sequence[Mapping[str, object]]) -> list[str]:
    """Check and sort a query's key columns.

    Args:
        key: The key columns, in the order the recipe names them.
        columns: The declared columns, as complete field objects.

    Returns:
        The key, sorted by column name.

    Raises:
        LockV1Error: `recipe.invalid_selection` for a key that is empty or names
            a column twice, or that names a column that is not a declared `int`
            or `string` column with `nullable: false` and `hashed: true`.
    """
    if not key or len(set(key)) != len(key):
        fail("recipe.invalid_selection", "a key names one or more columns, each once")
    declared = {str(column.get("name")): column for column in columns}
    for name in key:
        column = declared.get(name, {})
        fit = (
            column.get("type") in {"int", "string"} and column.get("nullable") is False
        )
        if not fit or column.get("hashed") is not True:
            fail(
                "recipe.invalid_selection",
                f"{name!r} is no hashed, non-null key column",
            )
    return sorted(key, key=str.encode)


def query_public_year(
    public_year: str | None, columns: Sequence[Mapping[str, object]]
) -> str | None:
    """Check the column that gives a query's publication year.

    Args:
        public_year: The column's name, or `None`.
        columns: The declared columns, as complete field objects.

    Returns:
        `public_year`, unchanged.

    Raises:
        LockV1Error: `recipe.invalid_selection` for a name that is not a
            declared `int` column.
    """
    types = {column.get("name"): column.get("type") for column in columns}
    if public_year is not None and types.get(public_year) != "int":
        fail("recipe.invalid_selection", "public_year names a declared int column")
    return public_year


def normalize_source_filter(
    value: object, resolve: Callable[[object], str]
) -> dict[str, list[str] | None]:
    """Normalize a source filter that a recipe states.

    The filter gives exactly one list, to include or to exclude. Each value is
    resolved to the key that the lock records, and the keys are deduplicated
    and sorted in byte order.

    Args:
        value: The filter as the recipe states it: `include` or `exclude`,
            with a list of values.
        resolve: What gives the key of one value, and rejects a value that
            breaks its form or that upstream does not have.

    Returns:
        `exclude` and `include`, of which one is a list and the other `None`.

    Raises:
        LockV1Error: `recipe.invalid_structure` for a filter that is not an
            object of those members, or a list that is not a list;
            `recipe.invalid_selection` for a filter that gives both lists or
            neither, or an empty list; and the codes of `resolve`.
    """
    if not isinstance(value, Mapping) or not value.keys() <= {"exclude", "include"}:
        fail("recipe.invalid_structure", "a source filter holds include or exclude")
    lists = cast("Mapping[str, object]", value)
    stated = {member: items for member, items in lists.items() if items is not None}
    if len(stated) != 1:
        fail(
            "recipe.invalid_selection",
            "a source filter states exactly one list, to include or to exclude",
        )
    ((member, items),) = stated.items()
    if not isinstance(items, list):
        fail("recipe.invalid_structure", "a list of a source filter is a list")
    if not items:
        fail(
            "recipe.invalid_selection",
            "an empty list of a source filter is not the same as no filter",
        )
    keys = sorted({resolve(item) for item in items}, key=str.encode)
    return {
        "exclude": keys if member == "exclude" else None,
        "include": keys if member == "include" else None,
    }


def query_sources(
    source_column: object,
    sources: object,
    columns: Sequence[Mapping[str, object]],
    release_src_ids: Iterable[str],
) -> dict[str, object]:
    """Normalize the source filter of a ChEMBL query, and its source column.

    Args:
        source_column: The column that the recipe names as the source of a
            row, or `None`.
        sources: The source filter that the recipe states, or `None`.
        columns: The declared columns, as complete field objects.
        release_src_ids: The `src_id` values that the `source` table of the
            pinned release holds, in decimal.

    Returns:
        `source_column` and `sources` as the lock records them.

    Raises:
        LockV1Error: `recipe.invalid_structure` for a source column that is
            neither `None` nor a string, and a `src_id` token that is neither a
            string nor an integer. `recipe.invalid_selection` for a filter
            without a source column or the reverse, and a source column that is
            not a declared, hashed `int` column. The same code rejects a
            `src_id` that breaks its form or that the release does not hold.
            The codes of `normalize_source_filter` apply as well.
    """
    if source_column is not None and not isinstance(source_column, str):
        fail("recipe.invalid_structure", "a source_column is a string")
    if sources is None:
        if source_column is not None:
            fail(
                "recipe.invalid_selection",
                "a query that names a source_column states a source filter",
            )
        return {"source_column": None, "sources": {"exclude": None, "include": None}}
    if source_column is None:
        fail(
            "recipe.invalid_selection",
            "a query that states a source filter names its source_column",
        )
    declared = {column.get("name"): column for column in columns}
    column = declared.get(source_column, {})
    if column.get("type") != "int" or column.get("hashed") is not True:
        fail(
            "recipe.invalid_selection",
            "source_column names a declared, hashed int column",
        )
    held = set(release_src_ids)

    def src_id(token: object) -> str:
        if isinstance(token, int) and not isinstance(token, bool):
            token = str(token)
        if not isinstance(token, str):
            fail("recipe.invalid_structure", "a src_id is a string or an integer")
        if not _DIGITS.fullmatch(token):
            fail("recipe.invalid_selection", f"{token!r} is not a src_id")
        canonical = token.lstrip("0") or "0"
        if not in_domain(canonical):
            fail("recipe.invalid_selection", "a src_id above 2**53 - 1")
        if canonical not in held:
            fail(
                "recipe.invalid_selection",
                f"the source table of the release holds no src_id {canonical}",
            )
        return canonical

    filtered = normalize_source_filter(sources, src_id)
    return {"source_column": source_column, "sources": filtered}


def query_rows_selected(
    query: Mapping[str, object],
    rows: Iterable[Mapping[str, object]],
    window: Mapping[str, str | None] | None,
) -> dict[str, object]:
    """Select the rows of a ChEMBL query by its source filter, then its window.

    A row is a candidate of the window only when it passes the filter, and it
    is selected when it passes both.

    Args:
        query: The query's `id_prefix`, `key`, `public_year`, `source_column`,
            and `sources`, in the form of a lock.
        rows: The rows that the statement returned, each with its declared
            columns as typed values.
        window: The selection window's `since` and `before`, or `None`.

    Returns:
        `selected`, the `_id` of each selected row in byte order, and
        `excluded`, the window's counts of candidates (`None` without a
        window).

    Raises:
        LockV1Error: The codes of `query_standard_values`, and those of
            `check_window` for the window.
    """
    selected = []
    excluded = None if window is None else {"imprecise": 0, "undated": 0}
    for row in rows:
        if not passes_query_sources(query, row):
            continue
        standard = query_standard_values(query, row)
        result = "pass"
        if window is not None and excluded is not None:
            span = interval(standard["_public_on"], standard["_public_precision"])
            result = outcome(span, window["since"], window["before"])
            if result in excluded:
                excluded[result] += 1
        if result == "pass":
            selected.append(str(standard["_id"]))
    return {"selected": sorted(selected, key=str.encode), "excluded": excluded}


def query_names(names: Sequence[str]) -> list[str]:
    """Order a recipe's queries by name; none repeats.

    Args:
        names: The names of the recipe's queries.

    Returns:
        The names in byte order, as `options.queries` holds them.

    Raises:
        LockV1Error: The codes of `check_query_name`, and `recipe.invalid_selection`
            for a name that occurs twice.
    """
    for name in names:
        check_query_name(name)
    if len(set(names)) != len(names):
        fail("recipe.invalid_selection", "two queries share a name")
    return sorted(names, key=str.encode)


def account_selection(
    ids: Iterable[str],
    upstream: Mapping[str, Mapping[str, object]],
    window: Mapping[str, str | None] | None,
) -> dict[str, object]:
    """Account for every requested ID of a selection.

    Args:
        ids: The requested IDs, canonical.
        upstream: What upstream answered for each ID: a `status` of
            `returned`, `removed`, `not_found`, or `after_pin`, and the
            public date and precision of a returned record.
        window: The selection window's `since` and `before`, or `None`.

    Returns:
        The `selected` IDs, the `missing` entries, and the window's
        `excluded` counts (`None` without a window).

    Raises:
        LockV1Error: `date.invalid` for a public date and precision that disagree, and
            the codes of `check_window` for the window.
        ValueError: For an unknown upstream status.
    """
    selected, missing = [], []
    excluded = None if window is None else {"imprecise": 0, "undated": 0}
    for unit in sorted(set(ids), key=str.encode):
        # An ID that upstream silently omitted is not_found.
        answer = upstream.get(unit, {"status": "not_found"})
        if answer["status"] in _UPSTREAM_REASONS:
            missing.append({"id": unit, "reason": answer["status"]})
            continue
        if answer["status"] == "omitted":
            # A successful answer that leaves the ID out.
            missing.append({"id": unit, "reason": "not_found"})
            continue
        if answer["status"] != "returned":
            message = f"unknown upstream status {answer['status']!r}"
            raise ValueError(message)
        result = "pass"
        if window is not None and excluded is not None:
            span = interval(answer["_public_on"], answer["_public_precision"])
            result = outcome(span, window["since"], window["before"])
            if result in excluded:
                excluded[result] += 1
        if result == "pass":
            selected.append(unit)
        else:
            missing.append({"id": unit, "reason": "outside_window"})
    return {"selected": selected, "missing": missing, "excluded": excluded}
