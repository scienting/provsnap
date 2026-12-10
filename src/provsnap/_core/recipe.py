# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Recipes: the TOML file that a person writes, and its normalization.

Implements the recipe model of ADR 0014, Recipes Are TOML, and
"Recipe Normalization" in the lock specification (`docs/spec/lock-v1.md`):
the pin, the record sets, file kinds, and the parts of a `pubchem` selection
with their frozen defaults, and the record of a ChEMBL query. Canonical IDs
are in `provsnap._core.ids`. ADR 0024, The Selection Recorded in the Lock,
gives the reasons for the normalized selection, and ADR 0058, A PubChem
Selection in Two Parts, those for the parts of a `pubchem` selection. ADR
0025, Date Windows and Record Dates, gives those for the dates of the pin
and the window. ADR 0036, The ChEMBL Query Contract and SQL Sandbox, gives
those for a query declaration.

A recipe is normalized before anything from it enters `content`. That way,
the order, case, and duplicates of its lists, the order of its sources, the
paths of its files, and the spelling out of a default never change a
snapshot ID.

A recipe looks like this:

    name = "egfr-affinity"
    version = "0.1.0"

    [[source]]
    id = "rcsb"
    as_of = 2026-11-25

    [source.select]
    ids_file = "pdb_ids.txt"
    files = ["mmcif"]
    public = { since = 2019-01-01, before = 2021-10-01 }

    [[source]]
    id = "pubchem"

    [source.select]
    headings = [
      "LogP",
      "Solubility",
      { heading = "Toxicity Summary", sources = { exclude = ["11933"] } },
      { heading = "Caco2 Permeability", labels = ["CC-BY-NC-4.0"] },
    ]

    [source.select.compounds]
    ids = ["2244", "3672"]
    all_headings = true

    [source.select.assays]
    ids_file = "aids.txt"
    sources = { exclude = ["ChEMBL"] }

    [[source]]
    id = "chembl"
    release = "37"

    [[source.select.query]]
    name = "egfr_activities"
    sql_file = "queries/egfr_activities.sql"
    id_prefix = "chembl.activity"
    key = ["activity_id"]
    public_year = "year"
    source_column = "src_id"
    sources = { exclude = [37, 38] }
    columns = [
      { name = "activity_id", type = "int", nullable = false },
      { name = "src_id", type = "int" },
      { name = "year", type = "int" },
    ]

A `pubchem` selection is written by its parts, and states at least one:

- `headings`, the main use, reads whole headings across PubChem. Each
  element is a heading, or a table that adds a source filter, `sources`, a
  restriction to license `labels`, or both, and may name its `heading_type`.
  TOML 1.0.0 keeps an inline table on one line, so a long list of entries
  may be written as `[[source.select.headings]]` tables instead, one for
  each heading.
  `linked_compounds = false` leaves out the compounds that the annotations
  link, which are taken by default when the record sets include `compounds`.
- `[source.select.compounds]` names compounds, by `ids` or `ids_file`, for
  their structures and computed properties, and for their annotations under
  its own `headings`, or under every heading with `all_headings = true`.
- `[source.select.assays]` requests assays by AID, by `ids` or `ids_file`,
  with an optional source filter on their depositors, `sources`.

A source filter is `sources = { include = [...] }` or
`sources = { exclude = [...] }`, never both. For `pubchem` each element is a
DSN or a current display name, which normalization resolves to the DSN
through PubChem's source table. For a `chembl` query each element is a
`src_id`, as an integer or as a string of digits. It is tested on the declared
column that `source_column` names. `rcsb` takes no source filter.

A window, `public`, tests the named compounds only, so it needs them, and it
needs `linked_compounds = false` beside whole headings. A label is checked
against the license registry of the run, which the caller hands to
`normalize_recipe` as `AnnotationLabels`. What upstream lists for a source
filter, PubChem's source table and the `src_id` values of the pinned ChEMBL
release, the caller hands to it as `Listed`.

The pure core reads no file. A recipe file is at most `MAX_RECIPE_SIZE`
bytes, the size cap of a lockfile, by "General Rules" in the lock
specification. `parse_recipe` tests the size of the file before it decodes
anything, so a larger file is `recipe.too_large` whatever else is wrong with
it. The cap holds for the recipe file alone. A caller that reads the file
reads at most `MAX_RECIPE_SIZE + 1` bytes, which is enough for that test, so
that a larger file is never read whole. `recipe_files` lists the files
that a recipe names, which the caller reads and hands to `normalize_recipe`
as bytes. An ID file holds ID tokens separated by ASCII whitespace; a query
file holds the query text. Both are UTF-8 text with no byte-order mark.

A recipe names each file by its path from the recipe's directory. The recipe
model checks the text of each path when the recipe is parsed, before any file
is read. A path breaks the model when it could name a file outside that
directory, or when another system or a shell would read it as another
file, since a recipe travels with its lock: `recipe_path_problem` states the
rules. A link that leaves the directory is the caller's to refuse when it
opens the file.

A message about an ID never quotes the ID, since an ID file may hold a secret
by mistake, and no error of a recipe is chained to an error of a library that
could hold the recipe's text. A message names where the ID stands instead:
its place in the recipe, such as `source[0].select.ids[2]`, or its line and
its place on the line in an ID file.

**Sources that the lock specification does not specify.**
"Recipe Normalization" in the lock specification fixes the defaults of the
three built-in sources and lets the specification of any other adapter fix
its own. The adapter of any other source, built in as the fixture's is or a
plugin, declares a selection rule (ADR 0031). The caller hands it to
`normalize_recipe` with the adapter's other declarations. The rule names the
parts of a selection that the source takes, among `ids`, `ids_file`,
`record_sets`, `window`, and `options`, the pattern of its IDs, and its default
record sets. Normalization then applies the general rules. Each ID is matched
whole against the pattern, with no case folded, and the list loses its
duplicates and is sorted in byte order. The record sets are checked against
those that the adapter declares, deduplicated, sorted, and defaulted. When the
rule takes `window`, `public` is normalized to `window`; when it takes
`options`, `options` is checked against the lock's general JSON rules;
otherwise `window` is null and `options` is `{}`. A part that the rule does not
take, a table of another source's parts among them, is refused with
`recipe.invalid_selection`. The three built-in sources keep their own rules
whatever the caller hands in, and a source with neither is
`lock.unknown_source`.
"""

import datetime as dt
import itertools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Annotated, Any, Final, Self

from pydantic import (
    AfterValidator,
    BeforeValidator,
    Discriminator,
    ValidationError,
    model_validator,
)

from provsnap._core import dates
from provsnap._core.adapters import AdapterDeclarations, SelectionRule
from provsnap._core.canonical import (
    MAX_INTEGER,
    JsonValue,
    canonical_json,
    check_float,
    check_string,
    decode_utf8,
    misuse,
)
from provsnap._core.errors import (
    DuplicateSourceError,
    InternalError,
    InvalidDateError,
    InvalidPinError,
    InvalidRecipeError,
    InvalidRecipeNameError,
    InvalidSelectionError,
    InvalidUnicodeError,
    RecipeTooLargeError,
    UnknownSourceError,
)
from provsnap._core.filters import SrcId
from provsnap._core.ids import (
    Place,
    id_file_place,
    id_tokens,
    is_csm_id,
    normalize_aids,
    normalize_declared_ids,
    normalize_ids,
)
from provsnap._core.json_text import payload_from_body, payload_text
from provsnap._core.license_ids import is_license_id, is_reserved_license
from provsnap._core.licensing import Registry, RegistryReference
from provsnap._core.lock import NAME_PATTERN, VERSION_PATTERN
from provsnap._core.model import (
    SHORT_NAME_PATTERN,
    TAG_MARK,
    Array,
    DateString,
    Model,
    NonEmptyArray,
    Options,
    ShortName,
    SourceId,
    ascending,
    first_error_type,
    freeze_object,
    rule_error,
    tag,
    thaw_object,
    validation_message,
)
from provsnap._core.pubchem import PubchemAccounting, SourceRow, source_of_name
from provsnap._core.queries import (
    ID_PREFIX_PATTERN,
    key_column_problem,
    public_year_problem,
    query_schema,
    source_column_problem,
)
from provsnap._core.selection import (
    HEADING_TYPES,
    PUBCHEM_RECORD_SETS,
    RCSB_CONTENT_TYPES,
    RCSB_FILE_KINDS,
    RCSB_RECORD_SETS,
    RCSB_RETURN_TYPES,
    RCSB_SIMILARITY_KINDS,
    RELEASE_PATTERN,
    Accounting,
    LabelRegistry,
    Missing,
    ReleaseId,
    feeding_problem,
    pubchem_feeds,
    window_bounds,
)
from provsnap._core.toml_text import read_toml
from provsnap._core.values import parse_date_string

RCSB_DEFAULT_RECORD_SETS = ("entries", "ligands", "polymer_entities")
"""The record sets of an `rcsb` selection that states none.

`files` joins them when the recipe states file kinds. The list is frozen
for lock version 1.
"""

RCSB_DEFAULT_FILE_KIND = "mmcif"
"""The file kind of `rcsb.files` when the recipe states none."""

PUBCHEM_DEFAULT_RECORD_SETS: Mapping[str, tuple[str, ...]] = {
    "headings": ("annotation_compound_links", "annotations", "compounds"),
    "compounds": ("compounds",),
    "compound_headings": ("annotation_compound_links", "annotations"),
    "assays": (
        "bioactivities",
        "bioactivity_compound_links",
        "bioactivity_target_links",
    ),
}
"""The default record sets of each part of a `pubchem` selection.

A selection that states no record sets has those of every part that it
states. Whole headings give `compounds` only while `linked_compounds` is not
set to false. Named compounds give the two annotation record sets only when
they have a heading entry or `all_headings`, which `compound_headings`
stands for here. The bulk file's `bioactivity_summaries` is in no default.
The lists are frozen for lock version 1.
"""

PUBCHEM_ANNOTATIONS = "pubchem.annotations"
"""The record set whose licenses a label of a `pubchem` selection names."""

SELECTION_PARTS = (
    "all_headings",
    "assay_sources",
    "assays",
    "compound_headings",
    "files",
    "headings",
    "ids",
    "linked_compounds",
    "options",
    "queries",
    "record_sets",
    "results_content_type",
    "search",
    "sources",
    "window",
)
"""The parts that a recipe's selection may state.

`ids` is an ID list, in the recipe or in a file: for `pubchem`, the named
compounds. `window` is the window on the public date. `files`, `headings`,
and `compound_headings`, the heading entries of named compounds, are lists
that are not empty. `assays` is a list of AIDs, `assay_sources` a source
filter on their depositors, and `all_headings` and `linked_compounds` are
flags. `sources` is a source filter for the selection as a whole, which no
built-in source takes: `pubchem` states its filters on heading entries and on
assays, `chembl` on queries, and `rcsb` has none.
"""

SELECTION_TAKES: Mapping[str, tuple[str, ...]] = {
    "rcsb": (
        "files",
        "ids",
        "record_sets",
        "results_content_type",
        "search",
        "sources",
        "window",
    ),
    "pubchem": (
        "all_headings",
        "assay_sources",
        "assays",
        "compound_headings",
        "headings",
        "ids",
        "linked_compounds",
        "record_sets",
        "window",
    ),
    "chembl": ("queries", "window"),
}
"""The parts that each built-in source's selection takes."""

SELECTION_NEEDS: Mapping[str, tuple[tuple[str, ...], ...]] = {
    "rcsb": (),
    "pubchem": (("headings", "ids", "assays"),),
    "chembl": (("queries",),),
}
"""The parts that each built-in source's selection needs.

Each group names alternatives: a selection states at least one part of each.
"""

SELECTION_BESIDE: Mapping[str, Mapping[str, str]] = {
    "pubchem": {
        "all_headings": "ids",
        "assay_sources": "assays",
        "compound_headings": "ids",
        "linked_compounds": "headings",
        "window": "ids",
    },
}
"""The parts that a source's selection states only beside another.

A `pubchem` window tests the named compounds, `all_headings` and
`compound_headings` belong to them, a source filter of assays to the assays,
and `linked_compounds` to the whole headings.
"""

COLUMN_DEFAULTS: Mapping[str, JsonValue] = {
    "nullable": True,
    "hashed": True,
    "role": None,
}
"""The attributes of a declared column that a recipe may omit, and their defaults."""

DATE_INVALID: Final = "date.invalid"
"""The code of `InvalidDateError`, as a literal for a model's rule."""

MAX_RECIPE_SIZE = 64 * 1024 * 1024
"""The largest recipe file that provsnap reads, in bytes: 64 MiB, the cap of a
lockfile, since a recipe's ID lists end up in its lock."""

_NAME = re.compile(NAME_PATTERN, re.ASCII)
_VERSION = re.compile(VERSION_PATTERN, re.ASCII)
_RELEASE = re.compile(RELEASE_PATTERN, re.ASCII)
_SHORT_NAME = re.compile(SHORT_NAME_PATTERN, re.ASCII)
_ID_PREFIX = re.compile(ID_PREFIX_PATTERN, re.ASCII)
_SRC_ID_TOKEN = re.compile(r"[0-9]+", re.ASCII)
_MAX_SRC_ID_DIGITS = len(str(MAX_INTEGER))
_DRIVE = re.compile(r"[A-Za-z]:", re.ASCII)
_IN_THE_DIRECTORY = "a path leads from the recipe's directory to a file in it"


def recipe_path_problem(path: str) -> str | None:
    """Tell what keeps a path from naming a file in the recipe's directory.

    A recipe names a file, an ID file or a query file, by its path from the
    recipe's directory, with `/` between its parts. The path is checked
    before any file is read, so its text alone must keep the file in that
    directory or below it. A recipe travels with its lock, so a path must
    also name the same file on every system and in every shell. These rules
    reject a path, and the first that it breaks is reported:

    - It is empty.
    - It holds a null character, which no path can hold.
    - It holds a backslash, which Windows reads as a separator, so that the
      path would name another file there, and `..` before a backslash would
      leave the directory.
    - It starts with `/`, or with a drive such as `C:`, which Windows reads
      as the start of another tree.
    - It starts with `~`, which a shell, or Python's `os.path.expanduser`,
      reads as a home directory, so that the path would name another file
      wherever it is expanded.
    - It has a part that is `..`, wherever the part stands.
    - It ends in a directory: its last part is empty or `.`.

    On Linux and macOS, a path with a backslash, a drive, or a leading `~`
    can name a file in the directory; it is refused all the same, so that
    every system reads a recipe alike. A part that is `.`, and two slashes
    in a row, stay in the directory and are allowed. A link is the caller's
    to refuse, when it opens the file.

    Args:
        path: The path, as the recipe writes it.

    Returns:
        `None` if the path passes; otherwise what is wrong, for a message.
    """
    parts = path.split("/")
    broken = (
        (path == "", "a path is not the empty string"),
        ("\x00" in path, f"{path!r} holds a null character, which no path can hold"),
        (
            "\\" in path,
            (
                f"{path!r} holds a backslash, which Windows reads as a separator:"
                " write / between the parts of a path"
            ),
        ),
        (path.startswith("/"), f"{path!r} is absolute: {_IN_THE_DIRECTORY}"),
        (
            _DRIVE.match(path) is not None,
            f"{path!r} starts with a drive: {_IN_THE_DIRECTORY}",
        ),
        (
            path.startswith("~"),
            (
                f"{path!r} starts with ~, which a shell expands to a home"
                f" directory: {_IN_THE_DIRECTORY}"
            ),
        ),
        (
            ".." in parts,
            f"{path!r} has .. as a part, which could leave the recipe's directory",
        ),
        (
            parts[-1] in {"", "."},
            f"{path!r} ends in a directory: {_IN_THE_DIRECTORY}",
        ),
    )
    return next((problem for fails, problem in broken if fails), None)


def _a_path(path: str) -> str:
    problem = recipe_path_problem(path)
    if problem is not None:
        raise rule_error(problem)
    return path


RecipePath = Annotated[str, AfterValidator(_a_path)]
"""The path of a file that a recipe names, which `recipe_path_problem` checks."""


def _a_date(value: object) -> object:
    # A date-time, or a time of day, where a date is expected is
    # `date.invalid`. TOML gives a date-time as a datetime, which is a date
    # subclass, and a time of day as a time.
    if isinstance(value, dt.datetime | dt.time):
        msg = f"{value} is not a date: write a date as YYYY-MM-DD, with no time"
        raise rule_error(msg, DATE_INVALID)
    return value


def _a_label(value: object) -> object:
    # ADR 0014: a release is a label, never a number.
    if type(value) is int or type(value) is float:
        msg = f'a release is a string: write release = "{value}", with quotes'
        raise rule_error(msg)
    return value


RecipeDate = Annotated[dt.date, BeforeValidator(_a_date)]
"""A TOML local date, and never a date-time or a time of day."""


class RecipeWindow(Model):
    """A recipe's window on the public date, `public`.

    Attributes:
        since: The inclusive lower bound, or `None`.
        before: The exclusive upper bound, or `None`.
    """

    since: RecipeDate | None = None
    before: RecipeDate | None = None


class RecipeSourceFilter(Model):
    """A source filter as a `pubchem` recipe states it: one list of names.

    Attributes:
        include: The DSNs or display names of the sources to keep, or `None`.
        exclude: The DSNs or display names of the sources to drop, or `None`.
    """

    include: Array[str] | None = None
    exclude: Array[str] | None = None


def _a_src_id_token(value: object) -> object:
    # TOML gives an integer or a string; anything else, a boolean included,
    # is neither form of a `src_id`.
    if type(value) not in {int, str}:
        msg = "a src_id is an integer or a string of digits"
        raise rule_error(msg)
    return value


SrcIdToken = Annotated[int | str, BeforeValidator(_a_src_id_token)]
"""One value of a `chembl` source filter, as a recipe writes it."""


class RecipeSrcIdFilter(Model):
    """A source filter as a `chembl` query states it: one list of `src_id`.

    Attributes:
        include: The `src_id` values to keep, as integers or strings of
            digits, or `None`.
        exclude: The `src_id` values to drop, likewise, or `None`.
    """

    include: Array[SrcIdToken] | None = None
    exclude: Array[SrcIdToken] | None = None


class RecipeQuery(Model):
    """One `[[source.select.query]]` table of a `chembl` source.

    Attributes:
        name: The record set's short name.
        sql: The query text, or `None` when `sql_file` names a file.
        sql_file: The path of a file that holds the query text, or `None`.
        id_prefix: The prefix of the record set's `_id` values.
        key: The columns that form the `_id`, in any order.
        public_year: The `int` column that gives the publication year, or
            `None`.
        source_column: The `int` column that gives each row's `src_id`, or
            `None`.
        sources: The source filter on that column, or `None`.
        columns: The declared output columns: field objects, in which
            `nullable`, `hashed`, and `role` may be omitted.
    """

    name: str
    sql: str | None = None
    sql_file: RecipePath | None = None
    id_prefix: str
    key: Array[str]
    public_year: str | None = None
    source_column: str | None = None
    sources: RecipeSrcIdFilter | None = None
    columns: Array[dict[str, Any]]


class RecipeHeading(Model):
    """One heading entry of a `pubchem` selection, written as a table.

    Attributes:
        heading: The heading, exactly as PubChem spells it.
        heading_type: The heading type, or `None` for `Compound`.
        sources: The source filter of the entry, or `None`.
        labels: The license labels to restrict the entry to, or `None`.
    """

    heading: str
    heading_type: str | None = None
    sources: RecipeSourceFilter | None = None
    labels: Array[str] | None = None


def _heading_tag(value: object) -> str:
    return TAG_MARK + ("name" if isinstance(value, str) else "entry")


def _a_heading_table(value: object) -> object:
    if not isinstance(value, dict | RecipeHeading):
        msg = (
            'a heading entry is a heading, such as "LogP", or a table, such as'
            ' { heading = "LogP", sources = { include = ["DrugBank"] } }'
        )
        raise rule_error(msg)
    return value


RecipeHeadingItem = Annotated[
    Annotated[str, tag("name")]
    | Annotated[RecipeHeading, BeforeValidator(_a_heading_table), tag("entry")],
    Discriminator(_heading_tag),
]
"""A heading entry: the heading alone, or a table that adds restrictions."""


class RecipeCompounds(Model):
    """The `[source.select.compounds]` table of a `pubchem` source.

    It names compounds, and says which of their annotations to select.

    Attributes:
        ids: The compound ID tokens, or `None`.
        ids_file: The path of a file of compound ID tokens, or `None`.
        headings: The heading entries whose annotations are selected for the
            named compounds, or `None`.
        all_headings: Whether every annotation of the named compounds is
            selected, or `None` when the recipe does not say.
    """

    ids: Array[str] | None = None
    ids_file: RecipePath | None = None
    headings: Array[RecipeHeadingItem] | None = None
    all_headings: bool | None = None


class RecipeAssays(Model):
    """The `[source.select.assays]` table of a `pubchem` source.

    Attributes:
        ids: The assay ID (AID) tokens, or `None`.
        ids_file: The path of a file of AID tokens, or `None`.
        sources: The source filter on the depositors of the assays, or
            `None`.
    """

    ids: Array[str] | None = None
    ids_file: RecipePath | None = None
    sources: RecipeSourceFilter | None = None


class RecipeRcsbFilters(Model):
    """Structured RCSB Search API v2 attribute filters (`search.filters`).

    Attributes:
        experimental_methods: Allowed experimental methods (e.g. `X-RAY DIFFRACTION`).
        resolution_max: Maximum resolution in angstroms.
        resolution_min: Minimum resolution in angstroms.
        r_free_max: Maximum R-free value.
        polymer_types: Allowed polymer entity types (e.g. `Protein`, `DNA`, `RNA`).
        taxon_ids: Allowed NCBI taxonomy IDs.
        uniprot_ids: Allowed UniProt accessions.
        comp_ids: Required bound ligand chemical component IDs.
        has_binding_affinity: Whether entries must carry curated binding affinity data.
        has_ligand: Whether entries must carry at least one non-polymer ligand.
        oligomeric_state: Allowed biological assembly oligomeric states.
        sequence_length_min: Minimum polymer sequence length.
        sequence_length_max: Maximum polymer sequence length.
        plddt_min: Minimum global pLDDT score for Computed Structure Models.
    """

    experimental_methods: Array[str] | None = None
    resolution_max: int | float | None = None
    resolution_min: int | float | None = None
    r_free_max: int | float | None = None
    polymer_types: Array[str] | None = None
    taxon_ids: Array[int] | None = None
    uniprot_ids: Array[str] | None = None
    comp_ids: Array[str] | None = None
    has_binding_affinity: bool | None = None
    has_ligand: bool | None = None
    oligomeric_state: Array[str] | None = None
    sequence_length_min: int | None = None
    sequence_length_max: int | None = None
    plddt_min: int | float | None = None


class RecipeRcsbSimilarity(Model):
    """One similarity clause in `[[source.select.search.similarity]]`.

    Attributes:
        kind: `sequence`, `structure`, or `chemical`.
        value: Target sequence, PDB/CSM entry ID, or SMILES/InChI string.
        sequence_type: `protein`, `dna`, or `rna` for sequence similarity.
        evalue_cutoff: E-value cutoff for sequence similarity.
        identity_cutoff: Sequence identity cutoff (`0` to `1`).
        operator: Structure search operator (e.g. `strict_shape_match`).
        match_type: Chemical search match type (e.g. `graph-relaxed`).
        descriptor_type: Chemical descriptor type (`SMILES` or `InChI`).
        assembly_id: Assembly ID for structure similarity.
        chain_id: Chain (`asym_id`) for structure similarity.
    """

    kind: str
    value: str
    sequence_type: str | None = None
    evalue_cutoff: int | float | None = None
    identity_cutoff: int | float | None = None
    operator: str | None = None
    match_type: str | None = None
    descriptor_type: str | None = None
    assembly_id: str | None = None
    chain_id: str | None = None


class RecipeRcsbSearch(Model):
    """The `[source.select.search]` table of an `rcsb` source.

    Attributes:
        return_type: Search granularity (`entry`, `polymer_entity`,
            `assembly`, or `non_polymer_entity`).
        filters: Structured attribute filters, or `None`.
        similarity: Similarity search clauses, or `None`.
        query: Inline raw Search API v2 JSON text, or `None`.
        query_file: Path to a raw Search API v2 JSON file, or `None`.
    """

    return_type: str | None = None
    filters: RecipeRcsbFilters | None = None
    similarity: Array[RecipeRcsbSimilarity] | None = None
    query: str | None = None
    query_file: RecipePath | None = None


class RecipeSelect(Model):
    """The `[source.select]` table of a source.

    Which members a source takes is fixed by the source.

    Attributes:
        ids: The ID tokens of `rcsb`, or `None`.
        ids_file: The path of a file of ID tokens of `rcsb`, or `None`.
        record_sets: The record sets, or `None` for the default.
        files: The file kinds of `rcsb`, or `None`.
        results_content_type: Structure content types of `rcsb`
            (`experimental`, `computational`), or `None`.
        search: Search API v2 query options of `rcsb`, or `None`.
        headings: The heading entries of whole headings of `pubchem`, or
            `None`.
        linked_compounds: Whether whole headings of `pubchem` also take the
            compounds that their annotations link, or `None` for the default.
        compounds: The named compounds of `pubchem`, or `None`.
        assays: The requested assays of `pubchem`, or `None`.
        sources: A source filter for `rcsb` provenance sources, or `None`.
        public: The window on the public date, or `None`.
        query: The queries of `chembl`, or `None`.
        options: Free-form options for a plugin adapter that declares
            `options` in its `SelectionRule`, or `None`.
    """

    ids: Array[str] | None = None
    ids_file: RecipePath | None = None
    record_sets: Array[str] | None = None
    files: Array[str] | None = None
    results_content_type: Array[str] | None = None
    search: RecipeRcsbSearch | None = None
    headings: Array[RecipeHeadingItem] | None = None
    linked_compounds: bool | None = None
    compounds: RecipeCompounds | None = None
    assays: RecipeAssays | None = None
    sources: RecipeSourceFilter | None = None
    public: RecipeWindow | None = None
    query: Array[RecipeQuery] | None = None
    options: dict[str, Any] | None = None


class RecipeSource(Model):
    """One `[[source]]` table of a recipe.

    Attributes:
        id: The source ID, such as `rcsb`.
        as_of: The date that fixes the source's state, or `None`.
        release: The release that fixes it, or `None`.
        select: What to select from the source, or `None` for the
            defaults.
    """

    id: str
    as_of: RecipeDate | None = None
    release: Annotated[str, BeforeValidator(_a_label)] | None = None
    select: RecipeSelect | None = None


class Recipe(Model):
    """A recipe, as its TOML text spells it.

    Attributes:
        name: The recipe's name.
        version: The recipe's version.
        source: The `[[source]]` tables, at least one.
    """

    name: str
    version: str
    source: NonEmptyArray[RecipeSource]


def parse_recipe(text: str | bytes) -> Recipe:
    """Parse the text of a recipe.

    The size of the file is tested first: the bytes, before they are
    decoded, or the UTF-8 form of a text, which is the file that holds it.
    The text is then read in two steps: as TOML 1.0.0 (`read_toml`), and
    then against the recipe model. Nothing is coerced, and a key that the
    recipe model does not know is an error, so that a misspelled key is
    reported, not ignored. The path of each file that the recipe names is
    checked here, so a path that could name a file outside the recipe's
    directory is rejected before any file is read.

    Args:
        text: The recipe's text, or the bytes of its file.

    Returns:
        The recipe, not yet normalized.

    Raises:
        InternalError: If `text` is neither `str` nor `bytes`.
        RecipeTooLargeError: If the file has more than `MAX_RECIPE_SIZE`
            bytes, whatever else is wrong with it.
        InvalidUnicodeError: If the bytes are not UTF-8, or the text starts
            with a byte-order mark or holds a surrogate.
        InvalidRecipeError: If the text is not TOML 1.0.0, as `read_toml`
            says; or if it breaks the recipe model: a key is unknown or
            absent, a value has the wrong type, or the path of a file breaks a
            rule of `recipe_path_problem`.
        InvalidDateError: If a date-time or a time of day stands where a
            date is expected.
    """
    if type(text) is bytes:
        _check_recipe_size(len(text))
        text = decode_utf8(text)
    elif type(text) is not str:
        raise misuse(text, "the text of a recipe")
    else:
        # Every code point takes at least one byte, so a text of more code
        # points than the cap is over it, and is never encoded. Otherwise, a lone
        # surrogate, which the text may hold, takes three bytes, as it would in
        # the file; the text is rejected for it once it is measured.
        if len(text) > MAX_RECIPE_SIZE:
            msg = (
                f"the recipe has {len(text)} characters, so more bytes than the"
                f" cap, {MAX_RECIPE_SIZE}"
            )
            raise RecipeTooLargeError(msg)
        _check_recipe_size(len(text.encode("utf-8", "surrogatepass")))
        if text.startswith("\ufeff"):
            msg = "the recipe starts with a byte-order mark"
            raise InvalidUnicodeError(msg)
    table = read_toml(text)
    try:
        return Recipe.model_validate(table)
    except ValidationError as error:
        # A recipe is a TOML table, so no failure is of the whole value, and
        # the root never shows in a message.
        message = validation_message(error, "recipe")  # pragma: no mutate
        date = first_error_type(error) == DATE_INVALID
    # Raised outside the handler, so that the error is not chained to
    # pydantic's, whose text holds the values of the recipe.
    raise (InvalidDateError if date else InvalidRecipeError)(message)


def _check_recipe_size(size: int) -> None:
    if size > MAX_RECIPE_SIZE:
        msg = f"the recipe file has {size} bytes, and the cap is {MAX_RECIPE_SIZE}"
        raise RecipeTooLargeError(msg)


def check_recipe_identity(name: str, version: str) -> tuple[str, str]:
    """Check a recipe's name and version.

    Both enter `content` unchanged.

    Args:
        name: The recipe's name: `^[a-z0-9][a-z0-9._-]{0,63}$`.
        version: The recipe's version: `^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$`.

    Returns:
        `(name, version)`, unchanged.

    Raises:
        InvalidRecipeNameError: If either breaks its pattern.
    """
    if _NAME.fullmatch(name) is None:
        msg = (
            f"the recipe name {name!r} is not a-z or 0-9, then up to 63 of a-z,"
            " 0-9, ., _, -"
        )
        raise InvalidRecipeNameError(msg)
    if _VERSION.fullmatch(version) is None:
        msg = (
            f"the recipe version {version!r} is not A-Z, a-z, or 0-9, then up to"
            " 63 of A-Z, a-z, 0-9, ., +, _, -"
        )
        raise InvalidRecipeNameError(msg)
    return name, version


def sort_source_ids(source_ids: Iterable[str]) -> list[str]:
    """Sort a recipe's source IDs.

    The order of the `[[source]]` tables does not matter.

    Args:
        source_ids: The source IDs, in the recipe's order.

    Returns:
        The IDs, sorted.

    Raises:
        DuplicateSourceError: If one ID occurs twice.
    """
    ordered = sorted(source_ids)
    for before, after in itertools.pairwise(ordered):
        if before == after:
            msg = f"the recipe names the source {before} twice"
            raise DuplicateSourceError(msg)
    return ordered


class Release(Model):
    """One release that upstream reports.

    Attributes:
        release: The release identifier, in the source's canonical form.
        date: The release date.
    """

    release: ReleaseId
    date: DateString


def resolve_pin(
    as_of: str | None, release: str | None, releases: Sequence[Release] | None
) -> dict[str, JsonValue]:
    """Resolve what a recipe states about a source's state.

    A source with releases takes exactly one of `as_of` and `release`.
    An `as_of` date resolves to the newest release on or before it; of two
    releases on that date, to the one whose identifier sorts last in byte
    order. The resolution uses the release history that upstream reports, and
    never the local clock. A source without releases takes neither, and is rolling.

    Args:
        as_of: The stated as-of date, as a date string, or `None`.
        release: The stated release, or `None`.
        releases: The releases that upstream reports, or `None` for a
            source without releases.

    Returns:
        The pin object: its `kind`, `as_of`, and `release`.

    Raises:
        InvalidPinError: If the statement does not fit the source, the stated
            release is not one that upstream lists, or `as_of` is later
            than the newest release or earlier than the first.
        InvalidDateError: If `as_of` is not a date string.
    """
    if releases is None:
        if as_of is not None or release is not None:
            msg = "a source without releases takes neither as_of nor release"
            raise InvalidPinError(msg)
        return {"kind": "rolling", "as_of": None, "release": None}
    one_of = "a source with releases takes exactly one of as_of and release"
    if release is not None:
        if as_of is not None:
            raise InvalidPinError(one_of)
        listed = {known.release for known in releases}
        if _RELEASE.fullmatch(release) is None or release not in listed:
            msg = f"the release {release!r} is not one that upstream lists"
            raise InvalidPinError(msg)
        return {"kind": "release", "as_of": None, "release": release}
    if as_of is None:
        raise InvalidPinError(one_of)
    day = parse_date_string(as_of)
    # Release identifiers are ASCII, so the order of `str` is byte order.
    dated = sorted((parse_date_string(known.date), known.release) for known in releases)
    if not dated or day > dated[-1][0]:
        msg = f"as_of {as_of} is later than the newest release upstream reports"
        raise InvalidPinError(msg)
    on_or_before = [name for when, name in dated if when <= day]
    if not on_or_before:
        msg = f"as_of {as_of} is earlier than the first release upstream reports"
        raise InvalidPinError(msg)
    return {"kind": "as_of", "as_of": as_of, "release": on_or_before[-1]}


def _record_sets(
    stated: Sequence[str] | None, default: Iterable[str], known: Sequence[str]
) -> set[str]:
    # A stated list names only record sets that the source has, and is not
    # empty.
    if stated is None:
        return set(default)
    if not stated:
        msg = "a stated list of record sets is not empty"
        raise InvalidSelectionError(msg)
    for name in stated:
        if name not in known:
            msg = f"{name!r} is not a record set of this source: {', '.join(known)}"
            raise InvalidSelectionError(msg)
    return set(stated)


def _canonical_decimal(value: float, name: str) -> str:
    if isinstance(value, bool):
        msg = f"{name} must be a finite number, not a boolean"
        raise InvalidSelectionError(msg)
    return canonical_json(check_float(float(value))).decode("ascii")


def _rcsb_non_negative_int(value: int, name: str) -> int:
    if isinstance(value, bool) or value < 0 or value > MAX_INTEGER:
        msg = f"{name} must be an integer from 0 to {MAX_INTEGER}"
        raise InvalidSelectionError(msg)
    return value


def _rcsb_string_list(values: Sequence[str], name: str) -> list[str]:
    if not values:
        msg = f"an empty list of {name} is not the same as none stated"
        raise InvalidSelectionError(msg)
    for item in values:
        if check_string(item) == "":
            msg = f"an element of {name} is not the empty string"
            raise InvalidSelectionError(msg)
    return sorted(set(values))


def _rcsb_filter_strings(filters: RecipeRcsbFilters, out: dict[str, JsonValue]) -> None:
    for field_name in (
        "experimental_methods",
        "polymer_types",
        "uniprot_ids",
        "comp_ids",
        "oligomeric_state",
    ):
        raw = getattr(filters, field_name)
        if raw is not None:
            out[field_name] = list(_rcsb_string_list(raw, field_name))


def _rcsb_filter_scalars(filters: RecipeRcsbFilters, out: dict[str, JsonValue]) -> None:
    for field_name in ("resolution_max", "resolution_min", "r_free_max", "plddt_min"):
        raw_num = getattr(filters, field_name)
        if raw_num is not None:
            out[field_name] = _canonical_decimal(raw_num, field_name)
    for field_name in ("sequence_length_min", "sequence_length_max"):
        raw_int = getattr(filters, field_name)
        if raw_int is not None:
            out[field_name] = _rcsb_non_negative_int(raw_int, field_name)
    for field_name in ("has_binding_affinity", "has_ligand"):
        raw_bool = getattr(filters, field_name)
        if raw_bool is not None:
            out[field_name] = raw_bool


def _rcsb_filters(filters: RecipeRcsbFilters) -> dict[str, JsonValue]:
    out: dict[str, JsonValue] = {}
    _rcsb_filter_strings(filters, out)
    if filters.taxon_ids is not None:
        if not filters.taxon_ids:
            msg = "an empty list of taxon_ids is not the same as none stated"
            raise InvalidSelectionError(msg)
        taxon_values: list[JsonValue] = [
            *sorted({_rcsb_non_negative_int(t, "taxon_ids") for t in filters.taxon_ids})
        ]
        out["taxon_ids"] = taxon_values
    _rcsb_filter_scalars(filters, out)
    if not out:
        msg = "rcsb search.filters must state at least one filter"
        raise InvalidSelectionError(msg)
    return out


def _rcsb_similarity(
    clauses: Sequence[RecipeRcsbSimilarity],
) -> list[dict[str, JsonValue]]:
    if not clauses:
        msg = "rcsb search.similarity must not be empty"
        raise InvalidSelectionError(msg)
    normalized: dict[bytes, dict[str, JsonValue]] = {}
    for clause in clauses:
        if clause.kind not in RCSB_SIMILARITY_KINDS:
            msg = (
                f"{clause.kind!r} is not a similarity kind of rcsb:"
                f" {', '.join(RCSB_SIMILARITY_KINDS)}"
            )
            raise InvalidSelectionError(msg)
        if check_string(clause.value) == "":
            msg = "rcsb similarity value must not be empty"
            raise InvalidSelectionError(msg)
        item: dict[str, JsonValue] = {"kind": clause.kind, "value": clause.value}
        for str_field in (
            "sequence_type",
            "operator",
            "match_type",
            "descriptor_type",
            "assembly_id",
            "chain_id",
        ):
            val = getattr(clause, str_field)
            if val is not None:
                if check_string(val) == "":
                    msg = f"rcsb similarity {str_field} must not be empty"
                    raise InvalidSelectionError(msg)
                item[str_field] = val
        for num_field in ("evalue_cutoff", "identity_cutoff"):
            num = getattr(clause, num_field)
            if num is not None:
                item[num_field] = _canonical_decimal(num, num_field)
        normalized[canonical_json(item)] = item
    return [normalized[key] for key in sorted(normalized)]


def _rcsb_raw_query(
    search: RecipeRcsbSearch, files_map: Mapping[str, bytes]
) -> str | None:
    if search.query is not None and search.query_file is not None:
        msg = "rcsb search gives query or query_file, not both"
        raise InvalidSelectionError(msg)
    if search.query is not None:
        raw_text = check_string(search.query)
        if raw_text == "":
            msg = "rcsb search.query must not be empty"
            raise InvalidSelectionError(msg)
        canonical = payload_text(raw_text)
        if not canonical.startswith("{"):
            msg = "rcsb search.query must be a JSON object"
            raise InvalidSelectionError(msg)
        return canonical
    if search.query_file is not None:
        canonical = payload_from_body(_file(files_map, search.query_file))
        if not canonical.startswith("{"):
            msg = "rcsb search.query_file must contain a JSON object"
            raise InvalidSelectionError(msg)
        return canonical
    return None


def _rcsb_search_options(
    search: RecipeRcsbSearch, files_map: Mapping[str, bytes]
) -> dict[str, JsonValue]:
    raw_query = _rcsb_raw_query(search, files_map)
    if (
        search.return_type is None
        and search.filters is None
        and search.similarity is None
        and raw_query is None
    ):
        msg = (
            "rcsb search must state at least one of return_type, filters,"
            " similarity, query, or query_file"
        )
        raise InvalidSelectionError(msg)
    if raw_query is not None and (
        search.filters is not None or search.similarity is not None
    ):
        msg = (
            "rcsb search query/query_file is mutually exclusive with filters"
            " and similarity"
        )
        raise InvalidSelectionError(msg)
    out: dict[str, JsonValue] = {
        "return_type": "entry",
        "filters": None,
        "similarity": None,
        "query": raw_query,
    }
    if search.return_type is not None:
        if search.return_type not in RCSB_RETURN_TYPES:
            msg = (
                f"{search.return_type!r} is not a return_type of rcsb:"
                f" {', '.join(RCSB_RETURN_TYPES)}"
            )
            raise InvalidSelectionError(msg)
        out["return_type"] = search.return_type
    if search.filters is not None:
        out["filters"] = _rcsb_filters(search.filters)
    if search.similarity is not None:
        out["similarity"] = list(_rcsb_similarity(search.similarity))
    return out


def _rcsb_content_types(
    results_content_type: Sequence[str] | None, ids: Sequence[str] | None
) -> list[str]:
    content_types = ["experimental"]
    if results_content_type is not None:
        if not results_content_type:
            msg = "results_content_type must not be empty when stated"
            raise InvalidSelectionError(msg)
        for item in results_content_type:
            if item not in RCSB_CONTENT_TYPES:
                msg = (
                    f"{item!r} is not a content type of rcsb:"
                    f" {', '.join(RCSB_CONTENT_TYPES)}"
                )
                raise InvalidSelectionError(msg)
        content_types = sorted(set(results_content_type))
    if any(is_csm_id(i) for i in (ids or ())) and "computational" not in content_types:
        msg = (
            "Computed Structure Model IDs require computational in"
            " results_content_type"
        )
        raise InvalidSelectionError(msg)
    return content_types


def _rcsb_source_name(name: str) -> str:
    if check_string(name) == "":
        msg = "an rcsb provenance source name must not be empty"
        raise InvalidSelectionError(msg)
    return name


def rcsb_selection(
    record_sets: Sequence[str] | None,
    files: Sequence[str] | None,
) -> tuple[list[str], dict[str, JsonValue]]:
    """Normalize the record sets and file kinds of `rcsb`.

    With no record sets stated, the selection has `entries`, `ligands`,
    and `polymer_entities`, plus `files` when file kinds are stated.
    When `files` is selected and no kind is stated, the kind is `mmcif`.
    An empty list of file kinds is the same as none.

    Args:
        record_sets: The stated record sets, or `None`.
        files: The stated file kinds, or `None`.

    Returns:
        The record sets, sorted, and the normalized `options` object.

    Raises:
        InvalidSelectionError: If any part breaks an `rcsb` selection rule.
    """
    return _rcsb_selection_full(
        RecipeSelect(record_sets=None if record_sets is None else tuple(record_sets),
                     files=None if files is None else tuple(files)),
        {},
        None,
    )


def _rcsb_selection_full(
    select: RecipeSelect,
    files_map: Mapping[str, bytes],
    ids: Sequence[str] | None,
) -> tuple[list[str], dict[str, JsonValue]]:
    kinds = sorted(set(select.files or ()))
    for kind in kinds:
        if kind not in RCSB_FILE_KINDS:
            msg = f"{kind!r} is not a file kind of rcsb: {', '.join(RCSB_FILE_KINDS)}"
            raise InvalidSelectionError(msg)
    default = [*RCSB_DEFAULT_RECORD_SETS, *(["files"] if kinds else [])]
    chosen = _record_sets(select.record_sets, default, RCSB_RECORD_SETS)
    if kinds and "files" not in chosen:
        msg = "file kinds are stated, but the record set files is not selected"
        raise InvalidSelectionError(msg)
    if "files" in chosen and not kinds:
        kinds = [RCSB_DEFAULT_FILE_KIND]
    content_types = _rcsb_content_types(select.results_content_type, ids)
    options: dict[str, JsonValue] = {
        "files": list(kinds),
        "return_type": "entry",
        "results_content_type": list(content_types),
        "sources": _source_filter(select.sources, _rcsb_source_name),
        "filters": None,
        "similarity": None,
        "query": None,
    }
    if select.search is not None:
        options.update(_rcsb_search_options(select.search, files_map))
    return sorted(chosen), options


class AnnotationLabels(Model):
    """The license registry of the run, as the labels of `pubchem` need it.

    Build one from a loaded registry with `annotation_labels`.

    Attributes:
        registry: The registry's version and digest, which `options.registry`
            records when a heading entry has labels.
        labels: The license IDs that a rule of the registry assigns to records
            of `pubchem.annotations`, sorted. A label is one of them.
    """

    registry: LabelRegistry
    labels: Annotated[Array[str], ascending()]


class Listed(Model):
    """What upstream lists that the source filters of a recipe resolve against.

    The caller reads each list once in the run, when the recipe states a
    filter that needs it.

    Attributes:
        pubchem_sources: PubChem's source table, or `None`.
        chembl_src_ids: The `src_id` values that the source table of the
            pinned ChEMBL release holds, in canonical form, or `None`.
    """

    pubchem_sources: Array[SourceRow] | None = None
    chembl_src_ids: Array[SrcId] | None = None


def annotation_labels(
    registry: Registry, reference: RegistryReference
) -> AnnotationLabels:
    """Give the labels that a `pubchem` selection may use under a registry.

    Args:
        registry: The license registry of the run.
        reference: Its `licensing.registry` member, from `read_registry`.

    Returns:
        The registry's version and digest, and the license IDs that its rules
        assign to `pubchem.annotations`.
    """
    return AnnotationLabels(
        registry=LabelRegistry(version=reference.version, sha256=reference.sha256),
        labels=tuple(sorted(registry.assigned(PUBCHEM_ANNOTATIONS))),
    )


def _names(stated: Sequence[str] | None, what: str) -> list[str] | None:
    # A list of labels: deduplicated and sorted, matched exactly. Left out, it
    # selects everything; empty, it would select nothing, so it is rejected
    # rather than read as no restriction.
    if stated is None:
        return None
    if not stated:
        msg = f"an empty list of {what}s is not the same as none stated"
        raise InvalidSelectionError(msg)
    for name in stated:
        if check_string(name) == "":
            msg = f"a {what} is not the empty string"
            raise InvalidSelectionError(msg)
    # Code-point order is the byte order of the UTF-8 form.
    return sorted(set(stated))


def _labels(
    stated: Sequence[str] | None, labels: AnnotationLabels | None
) -> list[str] | None:
    # A reserved label is rejected first and by itself, before any label meets
    # the registry, as "Window, Record Sets, and Options" in the lock
    # specification requires.
    names = _names(stated, "label") or []
    for label in names:
        if is_reserved_license(label):
            msg = f"the label {label} is a reserved ID"
            raise InvalidSelectionError(msg)
    for label in names:
        if not is_license_id(label):
            msg = f"the label {label!r} is not a license ID"
            raise InvalidSelectionError(msg)
    if names and labels is None:
        msg = "a label restriction needs the license registry of the run"
        raise InternalError(msg)
    for label in names:
        if labels is not None and label not in labels.labels:
            msg = f"no rule of the registry assigns the label {label} to an annotation"
            raise InvalidSelectionError(msg)
    return None if stated is None else names


def heading_entry(
    stated: str | RecipeHeading,
    labels: AnnotationLabels | None = None,
    table: Sequence[SourceRow] | None = None,
) -> dict[str, JsonValue]:
    """Normalize one heading entry of a `pubchem` selection.

    A heading type that the entry omits is `Compound`, a source filter that
    it omits has both lists null, and labels that it omits are null. The
    source filter is normalized by `pubchem_sources`, and labels are
    deduplicated and sorted and matched exactly. The heading and each label is
    a string that is not empty, and a stated list of labels is not empty.
    The heading type is one that `pubchem` has. A label is not a reserved ID,
    which is checked first; it is a license ID, and a rule of the registry
    assigns it to an annotation.

    Args:
        stated: The heading alone, or the entry's table.
        labels: The labels of the run's registry, or `None` when the recipe
            uses no label.
        table: PubChem's source table as the run read it, or `None` when the
            recipe states no source filter.

    Returns:
        The entry: `heading`, `heading_type`, `sources`, and `labels`.

    Raises:
        InvalidSelectionError: If the entry breaks one of these rules.
        InvalidUnicodeError: If a string holds a surrogate.
        InternalError: If the entry has labels and no registry is given, or a
            source filter and no source table.
    """
    entry = RecipeHeading(heading=stated) if isinstance(stated, str) else stated
    if check_string(entry.heading) == "":
        msg = "a heading is not the empty string"
        raise InvalidSelectionError(msg)
    heading_type = (
        HEADING_TYPES[0] if entry.heading_type is None else entry.heading_type
    )
    if heading_type not in HEADING_TYPES:
        msg = f"pubchem has no heading type {check_string(heading_type)!r}"
        raise InvalidSelectionError(msg)
    sources = pubchem_sources(entry.sources, table)
    entry_labels = _labels(entry.labels, labels)
    return {
        "heading": entry.heading,
        "heading_type": heading_type,
        "sources": sources,
        "labels": _strings(entry_labels),
    }


def _source_filter(
    stated: RecipeSourceFilter | RecipeSrcIdFilter | None,
    resolve: Callable[[Any], str],
) -> dict[str, JsonValue]:
    # One list, to include or to exclude, whose values resolve to the keys
    # that the lock records; with no filter, both lists are null.
    if stated is None:
        return {"exclude": None, "include": None}
    lists = {
        kind: values
        for kind, values in (("exclude", stated.exclude), ("include", stated.include))
        if values is not None
    }
    if len(lists) != 1:
        msg = "a source filter states exactly one list, to include or to exclude"
        raise InvalidSelectionError(msg)
    ((kind, values),) = lists.items()
    if not values:
        msg = "an empty list of a source filter is not the same as no filter"
        raise InvalidSelectionError(msg)
    # Code-point order is the byte order of the UTF-8 form.
    resolved: JsonValue = [*sorted({resolve(value) for value in values})]
    other = "include" if kind == "exclude" else "exclude"
    return {kind: resolved, other: None}


def pubchem_sources(
    stated: RecipeSourceFilter | None, table: Sequence[SourceRow] | None
) -> dict[str, JsonValue]:
    """Normalize a source filter of a `pubchem` selection.

    The filter gives one list, to include or to exclude, of sources that the
    recipe names by DSN or by current display name. Each name is resolved to
    its DSN through PubChem's source table, so two names of one source are
    one value, and the DSNs are deduplicated and sorted.

    Args:
        stated: The filter as the recipe states it, or `None`.
        table: PubChem's source table as the run read it, or `None` when the
            recipe states no filter.

    Returns:
        `{"exclude": [...] or null, "include": [...] or null}`, with at most
        one list.

    Raises:
        InvalidSelectionError: If the filter gives both lists or neither, an
            empty list, or a name that the table does not hold for exactly
            one source.
        InvalidUnicodeError: If a name holds a surrogate.
        InternalError: If a filter is stated and no source table is given.
    """
    if stated is not None and table is None:
        msg = "a source filter of pubchem needs PubChem's source table of the run"
        raise InternalError(msg)

    def resolve(name: str) -> str:
        return source_of_name(check_string(name), table or ())

    return _source_filter(stated, resolve)


def chembl_src_id(token: int | str, src_ids: Sequence[str] | None) -> str:
    """Resolve one value of a `chembl` source filter to its canonical `src_id`.

    A recipe writes a `src_id` as an integer or as a string of ASCII digits.
    Its canonical form is its value in decimal with no leading zeros, at most
    2^53 - 1, and the source table of the pinned release must hold it.

    Args:
        token: The value as the recipe writes it.
        src_ids: The `src_id` values of the pinned release, in canonical form.

    Returns:
        The `src_id`, such as `37`.

    Raises:
        InvalidSelectionError: If the token is not a `src_id`, is above
            2^53 - 1, or names a source that the release does not have.
        InternalError: If no `src_id` values of the release are given.

    Examples:
        >>> chembl_src_id("037", ["37"])
        '37'
    """
    text = str(token) if type(token) is int else token
    if type(text) is not str or _SRC_ID_TOKEN.fullmatch(text) is None:
        msg = f"{token!r} is not a src_id"
        raise InvalidSelectionError(msg)
    # The token is ASCII digits, so stripping any other character too would
    # change nothing.
    digits = text.lstrip("0") or "0"  # pragma: no mutate
    if len(digits) > _MAX_SRC_ID_DIGITS or int(digits) > MAX_INTEGER:
        msg = "a src_id is at most 2^53 - 1"
        raise InvalidSelectionError(msg)
    if src_ids is None:
        msg = "a source filter of chembl needs the src_id values of the release"
        raise InternalError(msg)
    if digits not in src_ids:
        msg = f"the source table of the release holds no src_id {digits}"
        raise InvalidSelectionError(msg)
    return digits


def query_sources(
    source_column: str | None,
    sources: RecipeSrcIdFilter | None,
    columns: Iterable[Mapping[str, JsonValue]],
    src_ids: Sequence[str] | None = None,
) -> dict[str, JsonValue]:
    """Normalize the source filter of a `chembl` query, with its column.

    A query that states a filter names, as `source_column`, a declared column
    of type `int` with `hashed: true` that gives each row's `src_id`; a query
    that states neither is recorded with a null column and both lists null.

    Args:
        source_column: The column that the recipe names, or `None`.
        sources: The filter as the recipe states it, or `None`.
        columns: The declared columns, as complete field objects.
        src_ids: The `src_id` values of the pinned release, or `None` when
            the query states no filter.

    Returns:
        `{"source_column", "sources"}`, as the lock records them.

    Raises:
        InvalidSelectionError: If the filter gives both lists, neither, or an
            empty list, or a value that `chembl_src_id` rejects; or if a
            filter or a column is stated without the other, or the column
            does not fit.
        InternalError: If a filter is stated and no `src_id` values are
            given.
    """
    recorded = _source_filter(sources, lambda token: chembl_src_id(token, src_ids))
    if sources is not None and source_column is None:
        msg = "a query that states a source filter names its source_column"
        raise InvalidSelectionError(msg)
    if sources is None and source_column is not None:
        msg = "a query that names a source_column states a source filter"
        raise InvalidSelectionError(msg)
    problem = source_column_problem(source_column, _by_name(columns))
    if problem is not None:
        raise InvalidSelectionError(problem)
    return {"source_column": source_column, "sources": recorded}


def heading_entries(
    stated: Iterable[str | RecipeHeading],
    labels: AnnotationLabels | None = None,
    table: Sequence[SourceRow] | None = None,
) -> list[dict[str, JsonValue]]:
    """Normalize one list of heading entries of a `pubchem` selection.

    Each entry is normalized by `heading_entry`. Entries that are then equal
    are one entry. One list selects one heading once, so two entries that
    share their heading and heading type and differ in a restriction are
    rejected. The two lists of a selection are normalized apart.

    Args:
        stated: The entries, in the recipe's order.
        labels: The labels of the run's registry, or `None`.
        table: PubChem's source table as the run read it, or `None`.

    Returns:
        The entries, sorted by heading, then heading type, each in the byte
        order of its UTF-8 form. An empty list states nothing.

    Raises:
        InvalidSelectionError: If an entry breaks a rule of `heading_entry`,
            or two entries for one heading differ.
        InvalidUnicodeError: If a string holds a surrogate.
        InternalError: If an entry has labels and no registry is given, or a
            source filter and no source table.
    """
    entries: dict[tuple[JsonValue, JsonValue], dict[str, JsonValue]] = {}
    for item in stated:
        entry = heading_entry(item, labels, table)
        key = (entry["heading"], entry["heading_type"])
        if entries.setdefault(key, entry) != entry:
            msg = (
                f"two entries of one list for the heading {key[0]!r} differ in a"
                " restriction"
            )
            raise InvalidSelectionError(msg)
    return [entries[key] for key in sorted(entries)]


def _pubchem_record_sets(
    select: RecipeSelect, parts: Mapping[str, bool]
) -> tuple[list[str], bool]:
    # The record sets, and `linked_compounds`, whose defaults follow each
    # other: whole headings give `compounds` unless linked compounds are
    # turned off, and linked compounds are on when `compounds` is selected.
    default: set[str] = set()
    for part, on in parts.items():
        if on:
            default.update(PUBCHEM_DEFAULT_RECORD_SETS[part])
    if select.linked_compounds is False and not parts["compounds"]:
        default.discard("compounds")
    chosen = _record_sets(select.record_sets, default, PUBCHEM_RECORD_SETS)
    linked = select.linked_compounds
    if linked is None:
        linked = "compounds" in chosen
    linked = parts["headings"] and linked
    if select.public is not None and linked:
        msg = "a window is stated while linked_compounds is true"
        raise InvalidSelectionError(msg)
    feeds = pubchem_feeds(
        headings=parts["headings"],
        linked_compounds=linked,
        compounds=parts["compounds"],
        compound_annotations=parts["compound_headings"],
        assays=parts["assays"],
    )
    problem = feeding_problem(
        chosen,
        feeds,
        compound_annotations=parts["compound_headings"],
        linked_compounds=linked,
    )
    if problem is not None:
        raise InvalidSelectionError(problem)
    return sorted(chosen), linked


def pubchem_selection(
    select: RecipeSelect,
    files: Mapping[str, bytes],
    labels: AnnotationLabels | None = None,
    listed: Listed | None = None,
    *,
    key: str = "select",
) -> tuple[list[str] | None, list[str], dict[str, JsonValue]]:
    """Normalize a `pubchem` selection.

    The selection states up to three parts: whole headings, named compounds,
    and assays. Every default is written out within a part that it states.
    Without stated record sets, it has the default record sets of each part,
    `PUBCHEM_DEFAULT_RECORD_SETS`. `linked_compounds`, when not stated, is
    true exactly when the record sets include `compounds`. What only upstream
    decides is left to the writer: the version and the revision of each
    assay, and the `missing` lists. The caller checks the parts first, with
    `check_selection_parts`.

    The named compounds are in the compounds table, and that table and the
    assays table each give their IDs, once. ID lists and restrictions are not
    empty, two entries of one list for one heading are equal, and every entry
    follows `heading_entry`. The source filter of the assays follows
    `pubchem_sources`, and `all_headings` does not stand beside heading
    entries. A window does not stand beside linked compounds,
    `linked_compounds` is not true without `compounds`, and every part and
    every record set feed each other.

    Args:
        select: The `[source.select]` table.
        files: The bytes of each ID file that the table names, by path.
        labels: The labels of the run's registry, or `None` when the
            selection uses no label.
        listed: What upstream lists for a source filter, or `None` when the
            selection states none.
        key: Where the table stands in the recipe, such as
            `source[1].select`, which the message about an ID that breaks its
            grammar names with the ID's index, as `source[1].select.assays.ids[0]`.

    Returns:
        The named compounds, sorted, or `None`; the record sets, sorted; and
        the `options` object as far as the recipe fixes it. Its bioactivity
        part has `requested`, the sorted AIDs, and `sources`; its
        whole-heading part has `entries` and `linked_compounds`.

    Raises:
        InvalidSelectionError: If the selection breaks one of these rules.
        InvalidSelectionIdError: If a compound ID or an AID breaks its
            grammar.
        InvalidUnicodeError: If a string holds a surrogate, or an ID file is
            not UTF-8 text.
        InternalError: If `files` lacks a file that the selection names, a
            label is used and no registry is given, or a source filter and no
            source table.
    """
    source_table = None if listed is None else listed.pubchem_sources
    compounds = select.compounds or RecipeCompounds()
    assays = select.assays or RecipeAssays()
    if select.ids is not None or select.ids_file is not None:
        msg = (
            "a pubchem selection names its compounds in its compounds table, as"
            " compounds.ids or compounds.ids_file"
        )
        raise InvalidSelectionError(msg)
    for name, table in (("compounds", select.compounds), ("assays", select.assays)):
        if table is not None and table.ids is None and table.ids_file is None:
            msg = (
                f"the {name} table gives no IDs: it needs {name}.ids or {name}.ids_file"
            )
            raise InvalidSelectionError(msg)
    ids = _id_list(
        compounds.ids, compounds.ids_file, files, _pubchem_ids, f"{key}.compounds.ids"
    )
    aids = _id_list(
        assays.ids, assays.ids_file, files, normalize_aids, f"{key}.assays.ids"
    )
    entries = heading_entries(select.headings or (), labels, source_table)
    named = heading_entries(compounds.headings or (), labels, source_table)
    all_headings = compounds.all_headings is True
    if all_headings and named:
        msg = "all_headings is true beside a list of heading entries"
        raise InvalidSelectionError(msg)
    filters = pubchem_sources(assays.sources, source_table)
    parts = {
        "headings": bool(entries),
        "compounds": ids is not None,
        "compound_headings": ids is not None and (all_headings or bool(named)),
        "assays": aids is not None,
    }
    chosen, linked = _pubchem_record_sets(select, parts)
    registry: JsonValue = None
    if labels is not None and any(
        entry["labels"] is not None for entry in (*entries, *named)
    ):
        registry = {
            "version": labels.registry.version,
            "sha256": labels.registry.sha256,
        }
    options: dict[str, JsonValue] = {
        "assays": None
        if aids is None
        else {"requested": _strings(aids), "sources": filters},
        "compounds": None
        if ids is None
        else {"all_headings": all_headings, "headings": [*named]},
        "headings": None
        if not entries
        else {"entries": [*entries], "linked_compounds": linked},
        "registry": registry,
    }
    return ids, chosen, options


def _strings(values: Sequence[str] | None) -> JsonValue:
    return None if values is None else [*values]


def _pubchem_ids(tokens: Iterable[str], place: Place) -> list[str]:
    return normalize_ids("pubchem", tokens, place)


PART_KEYS: Mapping[str, tuple[str, ...]] = {
    "all_headings": ("compounds.all_headings",),
    "assay_sources": ("assays.sources",),
    "assays": ("assays.ids", "assays.ids_file"),
    "compound_headings": ("compounds.headings",),
    "files": ("files",),
    "headings": ("headings",),
    "ids": ("ids", "ids_file"),
    "linked_compounds": ("linked_compounds",),
    "options": ("options",),
    "queries": ("query",),
    "record_sets": ("record_sets",),
    "results_content_type": ("results_content_type",),
    "search": ("search",),
    "sources": ("sources",),
    "window": ("public",),
}
"""The TOML keys under `[source.select]` that state each part, for messages.

The named compounds of `pubchem` are the exception: `PUBCHEM_ID_KEYS`.
"""

FILTER_PLACES: Mapping[str, str] = {
    "pubchem": "on a heading entry or in the assays table",
    "chembl": "on a query",
}
"""Where each built-in source states its source filters, for messages."""

PUBCHEM_ID_KEYS = ("compounds.ids", "compounds.ids_file")
"""The TOML keys that state the ID list of a `pubchem` selection."""


def _keys(source_id: str, part: str) -> tuple[str, ...]:
    if source_id == "pubchem" and part == "ids":
        return PUBCHEM_ID_KEYS
    return PART_KEYS[part]


def _alternatives(parts: Sequence[str]) -> str:
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + ", or " + parts[-1]


def check_selection_parts(source_id: str, states: Iterable[str]) -> None:
    """Check the parts that a source's selection states.

    A selection states only the parts that its source takes, and every part
    that its source needs. An `rcsb` selection takes no headings and no
    queries. A `pubchem` one needs whole headings, named compounds, or
    assays; a window, `all_headings`, or heading entries of its own for named
    compounds need named compounds; a source filter of assays needs assays;
    and `linked_compounds` needs whole headings. A `chembl` one takes no ID
    list and no record sets, and needs its queries. No built-in source takes
    a source filter for its selection as a whole, and the message says where
    the source's filters go, `FILTER_PLACES`. A source with no adapter is
    unknown, whatever its selection states. A message names each part by the
    TOML keys that state it, `PART_KEYS`.

    Args:
        source_id: The source ID.
        states: The parts that the selection states, each one of
            `SELECTION_PARTS`.

    Raises:
        UnknownSourceError: If provsnap has no adapter for the source.
        InvalidSelectionError: If the selection states a part that its
            source does not take, or lacks one that it needs.
        InternalError: If a state is not one of `SELECTION_PARTS`.
    """
    takes = SELECTION_TAKES.get(source_id)
    if takes is None:
        msg = f"provsnap has no adapter for the source {source_id!r}"
        raise UnknownSourceError(msg)
    stated = set(states)
    for part in sorted(stated):
        if part not in SELECTION_PARTS:
            msg = f"{part!r} is not a part of a selection"
            raise InternalError(msg)
        if part not in takes:
            # The ID list of `pubchem`, the one part whose keys differ by
            # source, is taken, so it never reaches this message.
            keys = " or ".join(PART_KEYS[part])
            msg = f"a {source_id} selection takes no {keys}"
            if part == "sources" and source_id in FILTER_PLACES:
                msg += f"; a source filter goes {FILTER_PLACES[source_id]}"
            raise InvalidSelectionError(msg)
    for group in SELECTION_NEEDS[source_id]:
        if not stated.intersection(group):
            keys = _alternatives([_keys(source_id, part)[0] for part in group])
            msg = f"a {source_id} selection needs {keys}"
            raise InvalidSelectionError(msg)
    for part, needed in sorted(SELECTION_BESIDE.get(source_id, {}).items()):
        if part in stated and needed not in stated:
            keys, beside = (" or ".join(_keys(source_id, p)) for p in (part, needed))
            msg = f"a {source_id} selection that states {keys} needs {beside}"
            raise InvalidSelectionError(msg)


def stated_parts(select: RecipeSelect) -> list[str]:
    """List the parts that a recipe's selection states.

    An empty list of file kinds, or of heading entries, is the same as none
    stated. An empty ID list or list of AIDs is stated, and is never read as
    no list. The ID list is `ids` or `ids_file`, in `[source.select]` or
    in the compounds table.

    Args:
        select: The `[source.select]` table.

    Returns:
        The parts, in the order of `SELECTION_PARTS`.
    """
    compounds = select.compounds or RecipeCompounds()
    assays = select.assays or RecipeAssays()
    stated = {
        "all_headings": compounds.all_headings is not None,
        "assay_sources": assays.sources is not None,
        "assays": assays.ids is not None or assays.ids_file is not None,
        "compound_headings": bool(compounds.headings),
        "files": bool(select.files),
        "headings": bool(select.headings),
        "ids": any(
            path is not None
            for path in (select.ids, select.ids_file, compounds.ids, compounds.ids_file)
        ),
        "linked_compounds": select.linked_compounds is not None,
        "options": select.options is not None,
        "queries": select.query is not None,
        "record_sets": select.record_sets is not None,
        "results_content_type": select.results_content_type is not None,
        "search": select.search is not None,
        "sources": select.sources is not None,
        "window": select.public is not None,
    }
    return [part for part in SELECTION_PARTS if stated[part]]


def check_query_name(name: str) -> str:
    """Check the name of a query.

    A query's name is the short name of its record set.

    Args:
        name: The name: `^[a-z][a-z0-9_]{0,63}$`.

    Returns:
        `name`, unchanged.

    Raises:
        InvalidSelectionError: If it breaks its pattern.
    """
    if _SHORT_NAME.fullmatch(name) is None:
        msg = (
            f"the query name {name!r} is not a-z, then up to 63 of a-z, 0-9, and _:"
            " the short name of a record set"
        )
        raise InvalidSelectionError(msg)
    return name


def query_text(sql: str | None, file: bytes | None, *, name: str = "a query") -> str:
    """Return the text of a query.

    A query gives exactly one of `sql`, its text, and `sql_file`, the
    path of a file that holds the text. The text is recorded exactly as
    supplied: the file's bytes are decoded as UTF-8, nothing is trimmed, and
    line endings are not changed.

    Args:
        sql: The recipe's `sql`, or `None`.
        file: The bytes of the file that `sql_file` names, or `None`.
        name: The query, for a message, such as `the query egfr`.

    Returns:
        The query text, which is not empty.

    Raises:
        InvalidSelectionError: If the query gives both or neither, or its
            text is empty.
        InvalidUnicodeError: If the file is not UTF-8 or starts with a
            byte-order mark, or the text holds a surrogate.
        InternalError: If `sql` is not a `str`, or `file` not
            `bytes`.
    """
    if sql is not None and file is None:
        text = check_string(sql)
    elif sql is None and file is not None:
        text = sql_from_file(file)
    else:
        msg = f"{name} gives exactly one of its text, sql, and a file, sql_file"
        raise InvalidSelectionError(msg)
    if text == "":
        msg = f"{name} has an empty text"
        raise InvalidSelectionError(msg)
    return text


def sql_from_file(data: bytes) -> str:
    """Return the query text of a query file.

    The text is the file's bytes decoded as UTF-8, exactly: nothing is
    trimmed, and line endings are not changed.

    Args:
        data: The bytes of the file.

    Returns:
        The query text.

    Raises:
        InternalError: If `data` is not `bytes`.
        InvalidUnicodeError: If the bytes are not UTF-8, or start with a
            byte-order mark, which is rejected and never dropped.
    """
    return decode_utf8(data)


def query_columns(columns: Iterable[Mapping[str, Any]]) -> list[dict[str, JsonValue]]:
    """Complete the declared columns of a query.

    Each column becomes a complete field object: the attributes that the
    recipe omits take the defaults `COLUMN_DEFAULTS`, which are written out.
    The columns are then sorted by name.

    Args:
        columns: The declared columns, as the recipe states them.

    Returns:
        The field objects, sorted by name.

    Raises:
        ProvsnapError: Each error that `query_schema` raises for columns
            that, with the three standard fields, do not form a valid
            description.
    """
    completed: list[dict[str, JsonValue]] = [
        {**COLUMN_DEFAULTS, **column} for column in columns
    ]
    query_schema(completed)
    # The schema holds, so each name is a column name: ASCII, and unique.
    return sorted(completed, key=lambda column: str(column["name"]))


def normalize_query_key(
    key: Sequence[str], columns: Iterable[Mapping[str, JsonValue]]
) -> list[str]:
    """Normalize the key of a query.

    The key is sorted by column name; the order in which the recipe names
    the key columns is not kept. A repeated key column is an error, not a
    duplicate to drop.

    Args:
        key: The key column names, in the recipe's order.
        columns: The declared columns, as complete field objects.

    Returns:
        The key, sorted.

    Raises:
        InvalidSelectionError: If the key is empty or names a column twice,
            or a key column is not a declared `int` or `string` column
            with `nullable: false` and `hashed: true`.
    """
    if not key or len(set(key)) != len(key):
        msg = "a key names one or more columns, each once"
        raise InvalidSelectionError(msg)
    by_name = _by_name(columns)
    for name in key:
        problem = key_column_problem(name, by_name)
        if problem is not None:
            raise InvalidSelectionError(problem)
    return sorted(key)


def check_public_year(
    public_year: str | None, columns: Iterable[Mapping[str, JsonValue]]
) -> str | None:
    """Check the column that gives a query's publication year.

    Args:
        public_year: The column name, or `None`.
        columns: The declared columns, as complete field objects.

    Returns:
        `public_year`, unchanged.

    Raises:
        InvalidSelectionError: If it names a column that is not a declared
            `int` column.
    """
    problem = public_year_problem(public_year, _by_name(columns))
    if problem is not None:
        raise InvalidSelectionError(problem)
    return public_year


def _by_name(
    columns: Iterable[Mapping[str, JsonValue]],
) -> dict[str, Mapping[str, JsonValue]]:
    return {str(column.get("name")): column for column in columns}


def sort_query_names(names: Iterable[str]) -> list[str]:
    """Sort the names of a source's queries.

    Args:
        names: The query names, in the recipe's order.

    Returns:
        The names, sorted.

    Raises:
        InvalidSelectionError: If two queries share a name.
    """
    ordered = sorted(names)
    for before, after in itertools.pairwise(ordered):
        if before == after:
            msg = f"two queries share the name {before!r}"
            raise InvalidSelectionError(msg)
    return ordered


def normalize_query(
    query: RecipeQuery, sql: str, src_ids: Sequence[str] | None = None
) -> dict[str, JsonValue]:
    """Record one query declaration as a lock records it.

    The declared columns must form a valid description with the three
    standard fields, which is checked first. The source filter and its
    column follow `query_sources`.

    Args:
        query: The declaration.
        sql: The query text: `query.sql`, or the text of its file.
        src_ids: The `src_id` values of the pinned release, or `None` when
            the query states no source filter.

    Returns:
        The query object: `name`, `sql`, `id_prefix`, `key`,
        `public_year`, `source_column`, `sources`, and `columns`.

    Raises:
        ProvsnapError: Each error that `query_columns` raises.
        InvalidSelectionError: If the key or `public_year` is unfit, or the
            name, the `id_prefix`, or the query text breaks its rule.
        InvalidUnicodeError: If the query text holds a surrogate.
    """
    check_query_name(query.name)
    columns = query_columns(query.columns)
    key = normalize_query_key(query.key, columns)
    public_year = check_public_year(query.public_year, columns)
    source = query_sources(query.source_column, query.sources, columns, src_ids)
    if _ID_PREFIX.fullmatch(query.id_prefix) is None:
        msg = f"the id_prefix {query.id_prefix!r} is not an _id prefix"
        raise InvalidSelectionError(msg)
    sql = query_text(sql, None, name=f"the query {query.name}")
    return {
        "name": query.name,
        "sql": sql,
        "id_prefix": query.id_prefix,
        "key": list(key),
        "public_year": public_year,
        **source,
        "columns": list(columns),
    }


class Bounds(Model):
    """The two bounds of a recipe's window, as date strings.

    They make a valid window: at least one bound, and `since` earlier than
    `before`.

    Attributes:
        since: The inclusive lower bound, or `None`.
        before: The exclusive upper bound, or `None`.
    """

    since: DateString | None
    before: DateString | None

    @model_validator(mode="after")
    def _the_bounds_make_a_window(self) -> Self:
        window_bounds(self.since, self.before)
        return self

    def window(self) -> dates.Window:
        """Return the window, as `provsnap._core.dates` takes it.

        Returns:
            The half-open window, for `dates.window_outcome` and
            `dates.closed_value`.
        """
        return window_bounds(self.since, self.before)


class NormalizedSource(Model):
    """One source of a recipe, normalized.

    It holds what the recipe states, with every default written out. The
    run adds the rest of the source's entry in `content`: the pin, from
    the releases that upstream reports (`resolve_pin`), and the accounting of
    the selection (`select_value`).

    Attributes:
        id: The source ID.
        as_of: The stated as-of date, or `None`.
        release: The stated release, or `None`.
        ids: The canonical IDs, sorted, or `None` when the recipe gives no
            ID list.
        record_sets: The short names of the requested record sets, sorted.
        window: The bounds of the window, or `None` when the recipe states
            none.
        options: The source's `options`, with its defaults written out.
    """

    id: SourceId
    as_of: DateString | None
    release: str | None
    ids: Array[str] | None
    record_sets: NonEmptyArray[ShortName]
    window: Bounds | None
    options: Options


class NormalizedRecipe(Model):
    """A recipe, normalized.

    Attributes:
        name: The recipe's name, which enters `content` unchanged.
        version: The recipe's version, which enters `content` unchanged.
        sources: The sources, sorted by ID.
    """

    name: str
    version: str
    sources: Array[NormalizedSource]


def recipe_files(recipe: Recipe) -> tuple[str, ...]:
    """List the files that a recipe names, for the caller to read.

    A path never enters `content`; the content of a file does. The recipe
    model has checked each path with `recipe_path_problem`, so none names a
    file outside the recipe's directory by its text. A link that leaves the
    directory is the caller's to refuse when it opens the file.

    Args:
        recipe: The recipe.

    Returns:
        Each ID file and query file, by its path as the recipe writes it,
        sorted, each once.
    """
    paths: set[str] = set()
    for source in recipe.source:
        select = source.select or RecipeSelect()
        for table in (select, select.compounds, select.assays):
            if table is not None and table.ids_file is not None:
                paths.add(table.ids_file)
        for query in select.query or ():
            if query.sql_file is not None:
                paths.add(query.sql_file)
        if select.search is not None and select.search.query_file is not None:
            paths.add(select.search.query_file)
    return tuple(sorted(paths))


def normalize_recipe(
    recipe: Recipe,
    files: Mapping[str, bytes],
    labels: AnnotationLabels | None = None,
    listed: Listed | None = None,
    *,
    declared: Mapping[str, AdapterDeclarations] | None = None,
) -> NormalizedRecipe:
    """Normalize a recipe.

    Args:
        recipe: The recipe.
        files: The bytes of each file that `recipe_files` lists, by path.
        labels: The labels of the run's license registry, from
            `annotation_labels`, which a label restriction of a `pubchem`
            selection needs; `None` when the recipe uses no label.
        listed: What upstream lists for the recipe's source filters: PubChem's
            source table and the `src_id` values of the pinned ChEMBL
            release; `None` when the recipe states no source filter.
        declared: The checked declarations of the adapters found for the
            recipe's sources, by source ID, from
            `provsnap._core.adapters.check_declarations`; `None` for none.
            A source that the lock specification does not specify is
            normalized by the selection rule of its adapter's declarations.

    Returns:
        The normalized recipe: what enters `content` from the recipe, with
        every default written out.

    Raises:
        InvalidRecipeNameError: If the name or the version breaks its
            pattern.
        DuplicateSourceError: If the recipe names one source twice.
        UnknownSourceError: If a source is neither one of the built-in sources
            nor one whose declarations give a selection rule.
        InvalidSelectionIdError: If an ID token breaks its source's grammar.
        InvalidSelectionError: If a selection names what its source does not
            have, or combines its parts wrongly.
        InvalidWindowError: If a window has no bound, or `since` is not
            earlier than `before`.
        InvalidUnicodeError: If a file is not UTF-8, or starts with a
            byte-order mark.
        InternalError: If `files` lacks a file that the recipe names, a label
            is used and `labels` is `None`, or a source filter is stated and
            `listed` lacks what it needs.
        ProvsnapError: Each error of a schema description, for declared
            query columns.
    """
    name, version = check_recipe_identity(recipe.name, recipe.version)
    order = sort_source_ids(source.id for source in recipe.source)
    # Each source with its index in the recipe, which a message names.
    by_id = {source.id: (index, source) for index, source in enumerate(recipe.source)}
    sources = tuple(
        _normalize_source(*by_id[source_id], files, labels, listed)
        if source_id in SELECTION_TAKES
        else _normalize_declared(*by_id[source_id], files, declared or {})
        for source_id in order
    )
    return NormalizedRecipe(name=name, version=version, sources=sources)


def _normalize_source(
    index: int,
    source: RecipeSource,
    files: Mapping[str, bytes],
    labels: AnnotationLabels | None,
    listed: Listed | None,
) -> NormalizedSource:
    select = source.select or RecipeSelect()
    key = f"source[{index}].select"
    if source.id in SELECTION_TAKES and source.id != "pubchem":
        # A table is stated even when it is empty, so a misplaced one is
        # reported and never read as nothing.
        for name, table in (("compounds", select.compounds), ("assays", select.assays)):
            if table is not None:
                msg = f"a {source.id} selection takes no {name} table"
                raise InvalidSelectionError(msg)
    check_selection_parts(source.id, stated_parts(select))
    ids = None
    if source.id == "pubchem":
        ids, record_sets, options = pubchem_selection(
            select, files, labels, listed, key=key
        )
    elif source.id == "rcsb":
        ids = _id_list(select.ids, select.ids_file, files, _rcsb_ids, f"{key}.ids")
        record_sets, options = _rcsb_selection_full(select, files, ids)
    else:
        src_ids = None if listed is None else listed.chembl_src_ids
        record_sets, options = _chembl_selection(select.query or (), files, src_ids)
    window = None
    if select.public is not None:
        # The bounds must make a window: at least one bound, and since earlier
        # than before.
        dates.parse_window(select.public.since, select.public.before)
        window = Bounds(
            since=_date_string(select.public.since),
            before=_date_string(select.public.before),
        )
    return NormalizedSource(
        id=source.id,
        as_of=_date_string(source.as_of),
        release=source.release,
        ids=None if ids is None else tuple(ids),
        record_sets=tuple(record_sets),
        window=window,
        options=freeze_object(options),
    )


def _normalize_declared(
    index: int,
    source: RecipeSource,
    files: Mapping[str, bytes],
    declared: Mapping[str, AdapterDeclarations],
) -> NormalizedSource:
    # A source that the lock specification does not specify, by the selection
    # rule that its adapter declares. Its adapter's own specification fixes
    # its defaults ("General Rules" of "Recipe Normalization").
    declarations = declared.get(source.id)
    if declarations is None or declarations.selection is None:
        msg = f"provsnap has no adapter for the source {source.id!r}"
        raise UnknownSourceError(msg)
    rule = declarations.selection
    select = source.select or RecipeSelect()
    for name, table in (("compounds", select.compounds), ("assays", select.assays)):
        if table is not None:
            msg = f"a {source.id} selection takes no {name} table"
            raise InvalidSelectionError(msg)
    _check_declared_parts(source.id, select, rule)
    key = f"source[{index}].select"

    def normalize(tokens: Iterable[str], place: Place) -> list[str]:
        return normalize_declared_ids(source.id, rule.matches, tokens, place)

    ids = _id_list(select.ids, select.ids_file, files, normalize, f"{key}.ids")
    # Each declared record set is named `<source ID>.<short name>`.
    prefix = f"{source.id}."
    known = sorted(name.removeprefix(prefix) for name in declarations.record_sets)
    record_sets = _record_sets(select.record_sets, rule.default_record_sets, known)
    window = None
    if select.public is not None:
        dates.parse_window(select.public.since, select.public.before)
        window = Bounds(
            since=_date_string(select.public.since),
            before=_date_string(select.public.before),
        )
    options_raw: dict[str, Any] = {} if select.options is None else select.options
    try:
        return NormalizedSource.model_validate(
            {
                "id": source.id,
                "as_of": _date_string(source.as_of),
                "release": source.release,
                "ids": None if ids is None else tuple(ids),
                "record_sets": tuple(sorted(record_sets)),
                "window": window,
                "options": options_raw,
            }
        )
    except ValidationError as error:
        message = validation_message(error, "options")  # pragma: no mutate
    raise InvalidSelectionError(message)


def _check_declared_parts(
    source_id: str, select: RecipeSelect, rule: SelectionRule
) -> None:
    # Every key that the selection states must be a part that the rule takes.
    # `ids` and `ids_file` are parts of their own here, where a built-in
    # source states its ID list by either. `public` maps to `window`.
    stated: list[tuple[str, str]] = []
    if select.ids is not None:
        stated.append(("ids", "ids"))
    if select.ids_file is not None:
        stated.append(("ids_file", "ids_file"))
    stated.extend(
        (PART_KEYS[part][0], part) for part in stated_parts(select) if part != "ids"
    )
    for key, part in sorted(stated):
        if part not in rule.parts:
            msg = f"a {source_id} selection takes no {key}"
            raise InvalidSelectionError(msg)


def _id_list(
    ids: Sequence[str] | None,
    ids_file: str | None,
    files: Mapping[str, bytes],
    normalize: Callable[[Iterable[str], Place], list[str]],
    key: str,
) -> list[str] | None:
    # A message about a token names its place and never the token: its index
    # in the list at `key`, or its line in the ID file, which a message about
    # the file as a whole names too.
    if ids is not None and ids_file is not None:
        msg = "a selection gives its IDs by ids or by ids_file, not both"
        raise InvalidSelectionError(msg)
    if ids is not None:
        return normalize(ids, lambda index: f"{key}[{index}]")
    if ids_file is not None:
        data = _file(files, ids_file)
        return normalize(id_tokens(data, ids_file), id_file_place(data, ids_file))
    return None


def _rcsb_ids(tokens: Iterable[str], place: Place) -> list[str]:
    return normalize_ids("rcsb", tokens, place)


def _chembl_selection(
    queries: Sequence[RecipeQuery],
    files: Mapping[str, bytes],
    src_ids: Sequence[str] | None,
) -> tuple[list[str], dict[str, JsonValue]]:
    # The record sets of a `chembl` selection are its declared queries.
    if not queries:
        msg = "a chembl selection declares at least one query"
        raise InvalidSelectionError(msg)
    names = sort_query_names(query.name for query in queries)
    recorded = {
        query.name: normalize_query(query, _sql(query, files), src_ids)
        for query in queries
    }
    options: dict[str, JsonValue] = {"queries": [recorded[name] for name in names]}
    return names, options


def _sql(query: RecipeQuery, files: Mapping[str, bytes]) -> str:
    file = None if query.sql_file is None else _file(files, query.sql_file)
    return query_text(query.sql, file, name=f"the query {query.name}")


def _file(files: Mapping[str, bytes], path: str) -> bytes:
    if path not in files:
        msg = f"the caller did not read {path!r}, which the recipe names"
        raise InternalError(msg)
    return files[path]


def _date_string(value: dt.date | None) -> str | None:
    # A TOML local date means that UTC date.
    return None if value is None else value.isoformat()


def select_value(
    source: NormalizedSource,
    *,
    missing: Sequence[Missing],
    excluded: dates.Excluded | None,
    closed: bool | None,
    parts: PubchemAccounting | None = None,
) -> dict[str, JsonValue]:
    """Build the `select` object of a source's entry.

    Args:
        source: The normalized source.
        missing: The IDs not selected, sorted by ID, as the accounting of the
            run gives them.
        excluded: The window's counts, from `dates.count_excluded`, or
            `None` when the source has no window.
        closed: The window's `closed`, from `dates.closed_value`, or
            `None`.
        parts: For a `pubchem` source, the accounting of its parts, from
            `provsnap._core.pubchem.account_pubchem`, which gives the
            `missing` list of the whole-heading part and the assays read and
            not read; `None` for any other source.

    Returns:
        The `select` object, as a JSON value.

    Raises:
        InternalError: If the window's counts or `closed` do not fit the
            window. For `pubchem`, also if `parts` is absent, or does not fit
            the parts of the selection, or if `missing` and `excluded` are not
            those of `parts.select`. For another source, if `parts` is given.
    """
    options = thaw_object(source.options)
    if (source.id == "pubchem") != (parts is not None):
        msg = "the accounting of parts is given exactly for a pubchem source"
        raise InternalError(msg)
    if parts is not None:
        _check_named(source, missing, excluded, parts.select)
        options = _pubchem_options(options, parts)
    window: JsonValue = None
    if source.window is None:
        if excluded is not None or closed is not None:
            msg = "a selection with no window has no excluded counts and no closed"
            raise InternalError(msg)
    elif excluded is None:
        msg = "a selection with a window has its excluded counts"
        raise InternalError(msg)
    else:
        window = {
            "role": "date.public",
            "since": source.window.since,
            "before": source.window.before,
            "closed": closed,
            "excluded": {"imprecise": excluded.imprecise, "undated": excluded.undated},
        }
    return {
        "ids": None if source.ids is None else list(source.ids),
        "missing": [{"id": entry.id, "reason": entry.reason} for entry in missing],
        "record_sets": list(source.record_sets),
        "window": window,
        "options": options,
    }


def _check_named(
    source: NormalizedSource,
    missing: Sequence[Missing],
    excluded: dates.Excluded | None,
    named: Accounting | None,
) -> None:
    # The named compounds are accounted once, by `account_pubchem`, so
    # `select.missing` and the window's counts are that accounting's own.
    if (named is None) != (source.ids is None):
        msg = "the named compounds are accounted exactly when the selection names some"
        raise InternalError(msg)
    accounted: list[str] = []
    if named is not None:
        accounted = sorted([*named.selected, *(entry.id for entry in named.missing)])
    if accounted != list(source.ids or ()):
        msg = "the accounting of the named compounds is not that of the requested IDs"
        raise InternalError(msg)
    expected = ((), None) if named is None else (named.missing, named.excluded)
    if (tuple(missing), excluded) != expected:
        msg = "missing and excluded are those of the accounting of the named compounds"
        raise InternalError(msg)


def _pubchem_options(
    normalized: dict[str, JsonValue], parts: PubchemAccounting
) -> dict[str, JsonValue]:
    # The normalized options with what upstream decided: the linked compounds
    # that are missing, and each requested assay read or missing.
    accounted = parts.value()
    headings, assays = normalized["headings"], normalized["assays"]
    taken = isinstance(headings, dict) and headings["linked_compounds"] is True
    if taken != (parts.headings is not None):
        msg = "the linked compounds are accounted exactly when they are taken"
        raise InternalError(msg)
    if isinstance(headings, dict):
        linked = accounted["headings"]
        missing = linked["missing"] if isinstance(linked, dict) else []
        headings = {**headings, "missing": missing}
    if isinstance(assays, dict) != (parts.assays is not None):
        msg = "the assays are accounted exactly when they are requested"
        raise InternalError(msg)
    read = accounted["assays"]
    # After the check above, the three conditions are equal; the last two only
    # narrow the types.
    if (
        isinstance(assays, dict)  # pragma: no mutate
        and isinstance(read, dict)
        and parts.assays
    ):
        aids = [entry.aid for entry in parts.assays.entries]
        aids += [entry.id for entry in parts.assays.missing]
        if sorted(aids) != assays["requested"]:
            msg = "the accounting of the assays is not that of the requested AIDs"
            raise InternalError(msg)
        assays = {
            "entries": read["entries"],
            "sources": assays["sources"],
            "missing": read["missing"],
        }
    return {**normalized, "headings": headings, "assays": assays}
