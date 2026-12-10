# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for a `pubchem` selection in a recipe, and its normalization.

Covers the `pubchem` rules of "Window, Record Sets, and Options" and the
assay IDs of "Identifiers" in the lock specification (`docs/spec/lock-v1.md`),
the recipe model of ADR 0014, and the parts of ADR 0058.
"""

from decimal import Decimal
from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

from provsnap._core.canonical import digest
from provsnap._core.dates import Excluded
from provsnap._core.errors import (
    InternalError,
    InvalidRecipeError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    ProvsnapError,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.licensing import read_registry
from provsnap._core.lock import validate_content
from provsnap._core.model import thaw_object, validation_message
from provsnap._core.pubchem import (
    AssayAnswer,
    PubchemRequest,
    SourceRow,
    account_pubchem,
)
from provsnap._core.recipe import (
    AnnotationLabels,
    Listed,
    NormalizedSource,
    RecipeCompounds,
    RecipeHeading,
    RecipeSelect,
    RecipeSourceFilter,
    RecipeSrcIdFilter,
    annotation_labels,
    chembl_src_id,
    heading_entries,
    heading_entry,
    normalize_recipe,
    parse_recipe,
    pubchem_selection,
    pubchem_sources,
    query_sources,
    recipe_files,
    select_value,
)
from provsnap._core.selection import LabelRegistry, PubchemSource

LABELS = AnnotationLabels(
    registry=LabelRegistry(version="2026.11.0", sha256="sha256:" + "a" * 64),
    labels=("CC-BY-4.0", "CC0-1.0", "LicenseRef-provsnap-unverified"),
)
"""The labels of a registry whose rules assign three licenses to annotations."""

NO_FILTER = {"exclude": None, "include": None}

ENTRY = {"heading_type": "Compound", "sources": NO_FILTER, "labels": None}

TABLE = (
    SourceRow(dsn="DrugBank", name="DrugBank"),
    SourceRow(dsn="811", name="HMDB"),
    SourceRow(dsn="ChEMBL", name="ChEMBL"),
    SourceRow(dsn="NCGC", name="NCATS"),
)
"""PubChem's source table, for these tests."""

LISTED = Listed(pubchem_sources=TABLE)


def _source(
    select: str, labels: AnnotationLabels | None = None, listed: Listed | None = LISTED
) -> NormalizedSource:
    recipe = parse_recipe(
        f'name = "r"\nversion = "1"\n[[source]]\nid = "pubchem"\n{select}'
    )
    (source,) = normalize_recipe(recipe, {}, labels, listed).sources
    return source


def _options(source: NormalizedSource) -> Any:  # noqa: ANN401 - a JSON value
    return thaw_object(source.options)


def _refused(
    select: str, message: str, error: type[ProvsnapError] = InvalidSelectionError
) -> None:
    with raises_exactly(error, message):
        _source(select, LABELS)


def test_whole_headings_are_the_main_use() -> None:
    """A list of headings is enough, and every default is written out."""
    source = _source('[source.select]\nheadings = ["LogP", "Melting Point", "LogP"]')
    assert source.ids is None
    assert source.record_sets == (
        "annotation_compound_links",
        "annotations",
        "compounds",
    )
    assert _options(source) == {
        "assays": None,
        "compounds": None,
        "headings": {
            "entries": [
                {"heading": "LogP", **ENTRY},
                {"heading": "Melting Point", **ENTRY},
            ],
            "linked_compounds": True,
        },
        "registry": None,
    }


@pytest.mark.parametrize(
    "select",
    [
        (
            '[source.select]\nheadings = ["LogP", { heading = "Solubility",'
            ' sources = { include = ["HMDB", "DrugBank", "811"] },'
            ' labels = ["CC0-1.0"] }]'
        ),
        (
            '[[source.select.headings]]\nheading = "Solubility"\nheading_type ='
            ' "Compound"\nlabels = ["CC0-1.0", "CC0-1.0"]\nsources = { include ='
            ' ["DrugBank", "811"] }\n[[source.select.headings]]\nheading = "LogP"'
        ),
    ],
)
def test_an_entry_is_a_heading_or_a_table_with_its_restrictions(select: str) -> None:
    """Inline tables and tables of their own give one normalized entry."""
    entries = _options(_source(select, LABELS))["headings"]["entries"]
    assert entries == [
        {"heading": "LogP", **ENTRY},
        {
            "heading": "Solubility",
            "heading_type": "Compound",
            "sources": {"exclude": None, "include": ["811", "DrugBank"]},
            "labels": ["CC0-1.0"],
        },
    ]
    assert _options(_source(select, LABELS))["registry"] == {
        "version": "2026.11.0",
        "sha256": "sha256:" + "a" * 64,
    }


def test_a_heading_entry_that_is_neither_text_nor_a_table_is_refused() -> None:
    """The message names both forms an entry may take."""
    with raises_exactly(
        InvalidRecipeError,
        'source[0].select.headings[0]: a heading entry is a heading, such as "LogP",'
        ' or a table, such as { heading = "LogP", sources = { include ='
        ' ["DrugBank"] } }',
    ):
        _source("[source.select]\nheadings = [1]")
    with raises_exactly(
        InvalidRecipeError,
        "source[0].select.headings[0].label: Extra inputs are not permitted",
    ):
        _source('[source.select]\nheadings = [{ heading = "x", label = "y" }]')


@pytest.mark.parametrize(
    ("select", "record_sets", "linked"),
    [
        (
            '[source.select]\nheadings = ["LogP"]\nlinked_compounds = false',
            ("annotation_compound_links", "annotations"),
            False,
        ),
        (
            '[source.select]\nheadings = ["LogP"]\nrecord_sets = ["annotations"]',
            ("annotations",),
            False,
        ),
        (
            '[source.select]\nheadings = ["LogP"]\nrecord_sets = ["compounds"]',
            ("compounds",),
            True,
        ),
        (
            (
                '[source.select]\nheadings = ["LogP"]\nlinked_compounds = false\n'
                '[source.select.compounds]\nids = ["2244"]'
            ),
            ("annotation_compound_links", "annotations", "compounds"),
            False,
        ),
    ],
)
def test_linked_compounds_follow_the_record_sets(
    select: str,
    record_sets: tuple[str, ...],
    linked: bool,  # noqa: FBT001 - a test parameter
) -> None:
    """Not stated, they are on exactly when `compounds` is selected."""
    source = _source(select)
    assert source.record_sets == record_sets
    assert _options(source)["headings"]["linked_compounds"] is linked


def test_named_compounds_and_assays_are_tables_of_their_own() -> None:
    """IDs are canonical, the filter is one list, and defaults are written out."""
    source = _source(
        "[source.select.compounds]\n"
        'ids = ["2244", "002244", "10"]\nall_headings = true\n'
        "[source.select.assays]\n"
        'ids = ["7909", "01000"]\nsources = { exclude = ["NCGC", "ChEMBL", "NCATS"] }'
    )
    assert source.ids == ("10", "2244")
    assert source.record_sets == (
        "annotation_compound_links",
        "annotations",
        "bioactivities",
        "bioactivity_compound_links",
        "bioactivity_target_links",
        "compounds",
    )
    assert _options(source) == {
        "assays": {
            "requested": ["1000", "7909"],
            "sources": {"exclude": ["ChEMBL", "NCGC"], "include": None},
        },
        "compounds": {"all_headings": True, "headings": []},
        "headings": None,
        "registry": None,
    }


def test_ids_come_from_files_too() -> None:
    """Both tables may name an ID file, which the caller reads."""
    recipe = parse_recipe(
        'name = "r"\nversion = "1"\n[[source]]\nid = "pubchem"\n'
        '[source.select.compounds]\nids_file = "cids.txt"\n'
        '[source.select.assays]\nids_file = "aids.txt"\n'
        'sources = { include = ["NCGC"] }\n'
    )
    assert recipe_files(recipe) == ("aids.txt", "cids.txt")
    files = {"cids.txt": b"2244\n10\n", "aids.txt": b"0001000 7909\r\n"}
    (source,) = normalize_recipe(recipe, files, None, LISTED).sources
    assert source.ids == ("10", "2244")
    assert _options(source)["assays"] == {
        "requested": ["1000", "7909"],
        "sources": {"exclude": None, "include": ["NCGC"]},
    }


@pytest.mark.parametrize(
    ("select", "message"),
    [
        (
            '[source.select]\nids = ["2244"]',
            (
                "a pubchem selection names its compounds in its compounds table, as"
                " compounds.ids or compounds.ids_file"
            ),
        ),
        (
            '[source.select.compounds]\nids = ["1"]\nids_file = "x"',
            "a selection gives its IDs by ids or by ids_file, not both",
        ),
        (
            "[source.select.assays]\nids = []",
            "an ID list holds at least one ID",
        ),
        (
            '[source.select]\nheadings = [""]',
            "a heading is not the empty string",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", heading_type = "Gene" }]',
            "pubchem has no heading type 'Gene'",
        ),
        (
            (
                '[source.select]\nheadings = [{ heading = "LogP", sources = {'
                " include = [] } }]"
            ),
            "an empty list of a source filter is not the same as no filter",
        ),
        (
            (
                '[source.select]\nheadings = [{ heading = "LogP", sources = {'
                ' include = [""] } }]'
            ),
            "PubChem's source table holds no source ''",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", labels = [] }]',
            "an empty list of labels is not the same as none stated",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", labels = [""] }]',
            "a label is not the empty string",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", labels = ["CC0 1.0"] }]',
            "the label 'CC0 1.0' is not a license ID",
        ),
        (
            (
                '[source.select]\nheadings = [{ heading = "LogP", labels ='
                ' ["LicenseRef-provsnap-unverified"] }]'
            ),
            "the label LicenseRef-provsnap-unverified is a reserved ID",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", labels = ["cc0-1.0"] }]',
            "no rule of the registry assigns the label cc0-1.0 to an annotation",
        ),
        (
            (
                '[source.select]\nheadings = ["LogP", { heading = "LogP", sources ='
                ' { include = ["DrugBank"] } }]'
            ),
            "two entries of one list for the heading 'LogP' differ in a restriction",
        ),
        (
            (
                "[source.select.compounds]\n"
                'ids = ["1"]\nall_headings = true\nheadings = ["LogP"]'
            ),
            "all_headings is true beside a list of heading entries",
        ),
        (
            (
                "[source.select.assays]\n"
                'ids = ["1"]\nsources = { include = ["NCGC"], exclude = ["ChEMBL"] }'
            ),
            "a source filter states exactly one list, to include or to exclude",
        ),
        (
            '[source.select.assays]\nids = ["1"]\nsources = { exclude = [] }',
            "an empty list of a source filter is not the same as no filter",
        ),
        (
            '[source.select.assays]\nids = ["1"]\nsources = {}',
            "a source filter states exactly one list, to include or to exclude",
        ),
        (
            (
                '[source.select]\nheadings = ["LogP"]\n'
                "public = { since = 2020-01-01 }\n"
                '[source.select.compounds]\nids = ["1"]'
            ),
            "a window is stated while linked_compounds is true",
        ),
        (
            (
                '[source.select]\nheadings = ["LogP"]\nlinked_compounds = true\n'
                'record_sets = ["annotations"]'
            ),
            "linked_compounds is true, and the record sets leave out compounds",
        ),
        (
            '[source.select]\nheadings = ["LogP"]\nrecord_sets = ["targets"]',
            (
                "'targets' is not a record set of this source:"
                " annotation_compound_links, annotations, bioactivities,"
                " bioactivity_compound_links,"
                " bioactivity_summaries, bioactivity_target_links, compounds"
            ),
        ),
        (
            (
                '[source.select]\nrecord_sets = ["annotations", "compounds"]\n'
                '[source.select.compounds]\nids = ["1"]'
            ),
            "no part of the selection feeds the record set annotations",
        ),
        (
            (
                '[source.select]\nrecord_sets = ["compounds"]\n'
                '[source.select.assays]\nids = ["1"]\n'
                '[source.select.compounds]\nids = ["1"]'
            ),
            "the bioactivity part feeds none of the record sets",
        ),
        (
            (
                '[source.select]\nrecord_sets = ["compounds"]\n'
                '[source.select.compounds]\nids = ["1"]\nheadings = ["LogP"]'
            ),
            (
                "headings are asked of the named compounds, and the record sets hold"
                " no annotation record set"
            ),
        ),
        (
            '[source.select.assays]\nids = ["1000.2"]',
            (
                "source[0].select.assays.ids[0] is not an assay ID: ASCII digits,"
                " not all 0"
            ),
        ),
    ],
)
def test_a_pubchem_selection_that_breaks_a_rule_is_refused(
    select: str, message: str
) -> None:
    """Each rule of the parts, the entries, the labels, and the record sets."""
    error = InvalidSelectionIdError if "assay ID" in message else InvalidSelectionError
    _refused(select, message, error)


def test_a_selection_alone_names_an_id_from_its_select_table() -> None:
    """Without a recipe around it, the place of an ID starts at `select`."""
    select = RecipeSelect(compounds=RecipeCompounds(ids=("1", "x")))
    with raises_exactly(
        InvalidSelectionIdError,
        "select.compounds.ids[1] is not a compound ID: ASCII digits, not all 0",
    ):
        pubchem_selection(select, {})
    with raises_exactly(
        InvalidSelectionIdError,
        "source[2].select.compounds.ids[1] is not a compound ID: ASCII digits,"
        " not all 0",
    ):
        pubchem_selection(select, {}, key="source[2].select")


def test_a_window_stands_beside_named_compounds_alone() -> None:
    """With linked compounds off, whole headings may stand beside it."""
    source = _source(
        '[source.select]\nheadings = ["LogP"]\nlinked_compounds = false\n'
        "public = { since = 2020-01-01 }\n"
        '[source.select.compounds]\nids = ["1"]'
    )
    assert source.window is not None
    assert _options(source)["headings"]["linked_compounds"] is False


@pytest.mark.parametrize(
    ("source", "table", "name"),
    [
        ('id = "rcsb"', '[source.select.compounds]\nids = ["6OAV"]', "compounds"),
        ('id = "rcsb"', "[source.select.compounds]", "compounds"),
        ('id = "rcsb"', '[source.select.assays]\nids = ["1"]', "assays"),
        (
            'id = "chembl"\nrelease = "37"',
            (
                '[source.select]\ncompounds = {}\nquery = [{ name = "q", sql = "x",'
                ' id_prefix = "c.q", key = ["k"], columns = [{ name = "k",'
                ' type = "int", nullable = false }] }]'
            ),
            "compounds",
        ),
        ('id = "chembl"\nrelease = "37"', "[source.select.assays]", "assays"),
    ],
)
def test_a_compounds_or_assays_table_belongs_to_pubchem(
    source: str, table: str, name: str
) -> None:
    """Even an empty one is a part that the other sources do not take."""
    recipe = parse_recipe(f'name = "r"\nversion = "1"\n[[source]]\n{source}\n{table}')
    source_id = source.split('"')[1]
    with raises_exactly(
        InvalidSelectionError, f"a {source_id} selection takes no {name} table"
    ):
        normalize_recipe(recipe, {})


@pytest.mark.parametrize("name", ["compounds", "assays"])
def test_a_pubchem_table_that_gives_no_ids_is_refused(name: str) -> None:
    """A header whose IDs were left out is never read as no part."""
    _refused(
        f'[source.select]\nheadings = ["LogP"]\n[source.select.{name}]',
        f"the {name} table gives no IDs: it needs {name}.ids or {name}.ids_file",
    )


@pytest.mark.parametrize("labels", [LABELS, None])
def test_a_reserved_label_is_refused_before_the_registry_is_asked(
    labels: AnnotationLabels | None,
) -> None:
    """It breaks its rule alone, and needs no registry."""
    with raises_exactly(
        InvalidSelectionError,
        "the label licenseref-provsnap-conflict is a reserved ID",
    ):
        _source(
            '[source.select]\nheadings = [{ heading = "LogP", labels ='
            ' ["AAA-1.0", "licenseref-provsnap-conflict", "CC0 1.0"] }]',
            labels,
        )
    with raises_exactly(
        InvalidSelectionError, "the label 'CC0 1.0' is not a license ID"
    ):
        _source(
            '[source.select]\nheadings = [{ heading = "LogP", labels ='
            ' ["AAA-1.0", "CC0 1.0"] }]',
            labels,
        )


def test_a_heading_entry_is_normalized_alone() -> None:
    """A string is the heading alone; restrictions are sorted and unique."""
    assert heading_entry("LogP") == {"heading": "LogP", **ENTRY}
    stated = RecipeHeading(
        heading="LogP",
        sources=RecipeSourceFilter(exclude=("HMDB", "DrugBank", "811")),
    )
    assert heading_entry(stated, None, TABLE)["sources"] == {
        "exclude": ["811", "DrugBank"],
        "include": None,
    }
    with raises_exactly(
        InternalError,
        "a source filter of pubchem needs PubChem's source table of the run",
    ):
        heading_entry(stated)
    assert heading_entries([]) == []
    surrogate = "U+D800 is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, surrogate):
        heading_entry("LogP\ud800")
    with raises_exactly(InvalidUnicodeError, surrogate):
        heading_entry(RecipeHeading(heading="x", heading_type="\ud800"))
    with raises_exactly(
        InternalError, "a label restriction needs the license registry of the run"
    ):
        heading_entry(RecipeHeading(heading="x", labels=("CC0-1.0",)))


def test_the_labels_of_a_registry_are_those_it_assigns_to_annotations() -> None:
    """Version, digest, and the licenses of the annotation rules."""
    data = b"""\
version = "2026.11.0"
share_alike_compatible = []
[licenses."CC0-1.0"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "not_required"
[record_sets."pubchem.annotations"]
columns = ["source_name"]
[record_sets."pubchem.compounds"]
columns = []
[rules."pubchem.annotations.a"]
record_set = "pubchem.annotations"
match = { source_name = "A" }
license = "CC0-1.0"
statement_url = "https://example.org/a"
checked_on = 2026-11-28
[licenses."CC-BY-4.0"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "required"
[rules."pubchem.compounds.default"]
record_set = "pubchem.compounds"
match = {}
license = "CC-BY-4.0"
statement_url = "https://example.org/c"
checked_on = 2026-11-28
"""
    labels = annotation_labels(*read_registry(data))
    assert labels == AnnotationLabels(
        registry=LabelRegistry(version="2026.11.0", sha256=digest(data)),
        labels=("CC0-1.0",),
    )


def _lock_source(source: NormalizedSource, **parts: Any) -> dict[str, Any]:  # noqa: ANN401 - any part
    accounting = account_pubchem(
        PubchemRequest(
            ids=source.ids,
            linked=parts.get("linked"),
            assays=parts.get("assays"),
            sources=SourceFilter.model_validate(_options(source)["assays"]["sources"])
            if _options(source)["assays"]
            else SourceFilter(exclude=None, include=None),
        ),
        parts.get("compounds", {}),
        None,
        parts.get("answers", {}),
    )
    missing = () if accounting.select is None else accounting.select.missing
    select = select_value(
        source, missing=missing, excluded=None, closed=None, parts=accounting
    )
    return {
        "id": "pubchem",
        "pin": {"kind": "rolling", "as_of": None, "release": None},
        "select": select,
    }


def test_the_accounting_of_the_parts_completes_the_lock() -> None:
    """The writer adds the linked compounds missing and each assay's pin."""
    source = _source(
        '[source.select]\nheadings = ["LogP"]\n'
        '[source.select.compounds]\nids = ["2244"]\n'
        '[source.select.assays]\nids = ["1000", "52"]\n'
        'sources = { exclude = ["ChEMBL"] }'
    )
    value = _lock_source(
        source,
        linked=("702", "2244"),
        assays=("1000", "52"),
        compounds={"2244": "not_found", "702": "returned"},
        answers={
            "1000": AssayAnswer(status="returned", dsn="NCGC", version=1, revision=2),
            "52": AssayAnswer(status="returned", dsn="ChEMBL", version=3, revision=1),
        },
    )
    options = value["select"]["options"]
    assert options["headings"]["missing"] == [{"id": "2244", "reason": "not_found"}]
    assert options["assays"] == {
        "entries": [{"aid": "1000", "version": 1, "revision": 2}],
        "sources": {"exclude": ["ChEMBL"], "include": None},
        "missing": [{"id": "52", "reason": "excluded_source"}],
    }
    assert type(PubchemSource.model_validate(value)) is PubchemSource
    record_sets = [
        {
            "name": f"pubchem.{short}",
            "tier": "exact" if short == "bioactivities" else "forward",
            "records": 0,
            "schema_sha256": digest(b"schema"),
            "root_sha256": digest(b""),
            "inputs": "observed",
            "derived_from": [],
            "transform": {
                "id": "demo.normalize",
                "version": 1,
                "params": {},
                "seed": None,
                "tools": [],
            },
            "recompute": "exact",
            "excluded": None,
        }
        for short in source.record_sets
    ]
    content: Any = {
        "name": "r",
        "version": "1",
        "parents": [],
        "sources": [value],
        "artifacts": [],
        "record_sets": record_sets,
    }
    validate_content(content)


def test_linked_compounds_turned_off_have_an_empty_missing_list() -> None:
    """Nothing is accounted for them, and nothing is missing."""
    source = _source('[source.select]\nheadings = ["LogP"]\nlinked_compounds = false')
    value = _lock_source(source)
    assert value["select"]["options"]["headings"]["missing"] == []


@pytest.mark.parametrize(
    ("select", "parts", "message"),
    [
        (
            '[source.select]\nheadings = ["LogP"]',
            {},
            "the linked compounds are accounted exactly when they are taken",
        ),
        (
            '[source.select]\nheadings = ["LogP"]\nlinked_compounds = false',
            {"linked": ("1",), "compounds": {"1": "returned"}},
            "the linked compounds are accounted exactly when they are taken",
        ),
        (
            '[source.select.assays]\nids = ["1"]',
            {},
            "the assays are accounted exactly when they are requested",
        ),
        (
            '[source.select.compounds]\nids = ["1"]',
            {
                "assays": ("1",),
                "compounds": {"1": "returned"},
                "answers": {"1": AssayAnswer(status="removed")},
            },
            "the assays are accounted exactly when they are requested",
        ),
        (
            '[source.select.assays]\nids = ["1"]',
            {"assays": ("2",), "answers": {"2": AssayAnswer(status="removed")}},
            "the accounting of the assays is not that of the requested AIDs",
        ),
    ],
)
def test_the_accounting_fits_the_parts_of_the_selection(
    select: str, parts: dict[str, Any], message: str
) -> None:
    """A part accounted that the selection lacks, or the reverse, is a defect."""
    source = _source(select)
    with raises_exactly(InternalError, message):
        _lock_source(source, **parts)


def test_the_accounting_of_parts_belongs_to_pubchem_alone() -> None:
    """It is required for `pubchem`, and refused for any other source."""
    source = _source('[source.select]\nheadings = ["LogP"]\nlinked_compounds = false')
    message = "the accounting of parts is given exactly for a pubchem source"
    with raises_exactly(InternalError, message):
        select_value(source, missing=(), excluded=None, closed=None)
    rcsb = source.model_copy(update={"id": "rcsb"})
    accounting = account_pubchem(
        PubchemRequest(
            ids=None,
            linked=None,
            assays=None,
            sources=SourceFilter(exclude=None, include=None),
        ),
        {},
        None,
        {},
    )
    with raises_exactly(InternalError, message):
        select_value(
            rcsb,
            missing=(),
            excluded=untyped(None),
            closed=None,
            parts=accounting,
        )
    assert Excluded(imprecise=0, undated=0).imprecise == 0


def test_the_named_compounds_are_accounted_once() -> None:
    """`missing` and `excluded` are those of `parts.select`, or it is a defect."""
    source = _source('[source.select.compounds]\nids = ["2244", "702"]')
    accounting = account_pubchem(
        PubchemRequest(
            ids=source.ids,
            linked=None,
            assays=None,
            sources=SourceFilter(exclude=None, include=None),
        ),
        {"2244": "not_found", "702": "returned"},
        None,
        {},
    )
    assert accounting.select is not None
    value = select_value(
        source,
        missing=accounting.select.missing,
        excluded=None,
        closed=None,
        parts=accounting,
    )
    assert value["missing"] == [{"id": "2244", "reason": "not_found"}]
    message = "missing and excluded are those of the accounting of the named compounds"
    with raises_exactly(InternalError, message):
        select_value(source, missing=(), excluded=None, closed=None, parts=accounting)
    other = source.model_copy(update={"ids": ("2244", "3672")})
    with raises_exactly(
        InternalError,
        "the accounting of the named compounds is not that of the requested IDs",
    ):
        select_value(
            other,
            missing=accounting.select.missing,
            excluded=None,
            closed=None,
            parts=accounting,
        )
    unnamed = source.model_copy(update={"ids": None})
    with raises_exactly(
        InternalError,
        "the named compounds are accounted exactly when the selection names some",
    ):
        select_value(unnamed, missing=(), excluded=None, closed=None, parts=accounting)


@pytest.mark.parametrize(
    ("select", "message"),
    [
        (
            (
                '[source.select]\nheadings = [{ heading = "LogP", sources = {'
                ' include = ["Drugbank"] } }]'
            ),
            "PubChem's source table holds no source 'Drugbank'",
        ),
        (
            '[source.select]\nheadings = [{ heading = "LogP", sources = {} }]',
            "a source filter states exactly one list, to include or to exclude",
        ),
        (
            '[source.select]\nheadings = ["LogP"]\nsources = { include = ["811"] }',
            (
                "a pubchem selection takes no sources; a source filter goes on a"
                " heading entry or in the assays table"
            ),
        ),
        (
            (
                '[source.select]\nheadings = ["LogP"]\n[source.select.compounds]\n'
                'ids = ["1"]\n[source.select.assays]\nsources = { include = ["811"] }'
            ),
            (
                "a pubchem selection that states assays.sources needs assays.ids or"
                " assays.ids_file"
            ),
        ),
    ],
)
def test_a_source_filter_that_breaks_a_rule_is_refused(
    select: str, message: str
) -> None:
    """One list of names that PubChem's source table holds for one source each."""
    _refused(select, message)


def test_display_names_and_dsns_name_one_source() -> None:
    """Two names of one source are one value, and only the DSN is recorded."""
    by_name = pubchem_sources(RecipeSourceFilter(include=("HMDB", "811")), TABLE)
    assert by_name == {"exclude": None, "include": ["811"]}
    assert pubchem_sources(None, None) == NO_FILTER


def test_an_rcsb_selection_accepts_a_source_filter() -> None:
    """An rcsb selection normalizes a provenance source filter."""
    recipe = parse_recipe(
        'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\n'
        '[source.select]\nsources = { exclude = ["ModelArchive"] }'
    )
    (src,) = normalize_recipe(recipe, {}).sources
    assert thaw_object(src.options)["sources"] == {
        "exclude": ["ModelArchive"],
        "include": None,
    }


SRC_IDS = ("0", "1", "37", "38", "9")
"""The `src_id` values of a release, for these tests."""

COLUMNS: list[dict[str, Any]] = [
    {
        "name": "activity_id",
        "type": "int",
        "nullable": False,
        "hashed": True,
        "role": None,
    },
    {"name": "doc_src", "type": "int", "nullable": True, "hashed": False, "role": None},
    {"name": "src_id", "type": "int", "nullable": True, "hashed": True, "role": None},
]


@pytest.mark.parametrize(
    ("token", "src_id"), [(37, "37"), ("037", "37"), (0, "0"), ("000", "0")]
)
def test_a_src_id_is_an_integer_or_a_string_of_digits(
    token: int | str, src_id: str
) -> None:
    """Its canonical form is decimal with no leading zero."""
    assert chembl_src_id(token, SRC_IDS) == src_id


@pytest.mark.parametrize(
    ("token", "src_ids", "error", "message"),
    [
        ("ChEMBL", SRC_IDS, InvalidSelectionError, "'ChEMBL' is not a src_id"),
        (-1, SRC_IDS, InvalidSelectionError, "-1 is not a src_id"),
        ("-1", SRC_IDS, InvalidSelectionError, "'-1' is not a src_id"),
        (
            "9007199254740992",
            SRC_IDS,
            InvalidSelectionError,
            "a src_id is at most 2^53 - 1",
        ),
        ("9" * 5000, SRC_IDS, InvalidSelectionError, "a src_id is at most 2^53 - 1"),
        (
            "99",
            SRC_IDS,
            InvalidSelectionError,
            "the source table of the release holds no src_id 99",
        ),
        (
            "1",
            None,
            InternalError,
            "a source filter of chembl needs the src_id values of the release",
        ),
        (True, SRC_IDS, InvalidSelectionError, "True is not a src_id"),
        # Neither an integer nor a string, so its text is never read as one.
        (Decimal(37), SRC_IDS, InvalidSelectionError, "Decimal('37') is not a src_id"),
    ],
)
def test_a_value_that_is_not_a_src_id_of_the_release_is_refused(
    token: object,
    src_ids: tuple[str, ...] | None,
    error: type[ProvsnapError],
    message: str,
) -> None:
    """A value breaks its form, its range, or is one that the release lacks."""
    with raises_exactly(error, message):
        chembl_src_id(untyped(token), src_ids)


def test_a_query_states_its_source_filter_with_its_column() -> None:
    """Both or neither, and the column is a declared, hashed int column."""
    stated = RecipeSrcIdFilter(exclude=(38, "037", 9))
    assert query_sources("src_id", stated, COLUMNS, SRC_IDS) == {
        "source_column": "src_id",
        "sources": {"exclude": ["37", "38", "9"], "include": None},
    }
    assert query_sources(None, None, COLUMNS) == {
        "source_column": None,
        "sources": NO_FILTER,
    }
    for column, sources, message in (
        (None, stated, "a query that states a source filter names its source_column"),
        ("src_id", None, "a query that names a source_column states a source filter"),
        (
            "doc_src",
            stated,
            "source_column 'doc_src' is not a declared, hashed int column",
        ),
    ):
        with raises_exactly(InvalidSelectionError, message):
            query_sources(column, sources, COLUMNS, SRC_IDS)


@pytest.mark.parametrize("value", ["true", "37.0", "[37]", "{ id = 37 }"])
def test_a_src_id_of_another_type_is_refused(value: str) -> None:
    """A value is an integer or a string of digits, and the message says so."""
    recipe = (
        'name = "r"\nversion = "1"\n[[source]]\nid = "chembl"\nrelease = "37"\n'
        '[[source.select.query]]\nname = "q"\nsql = "SELECT 1"\n'
        'id_prefix = "chembl.q"\nkey = ["activity_id"]\nsource_column = "src_id"\n'
        f"sources = {{ exclude = [1, {value}] }}\n"
        'columns = [{ name = "activity_id", type = "int", nullable = false },'
        ' { name = "src_id", type = "int" }]\n'
    )
    with raises_exactly(
        InvalidRecipeError,
        "source[0].select.query[0].sources.exclude[1]: a src_id is an integer or a"
        " string of digits",
    ):
        parse_recipe(recipe)


@pytest.mark.parametrize(
    ("src_id", "message"),
    [
        *(
            (src_id, "String should match pattern '^(0|[1-9][0-9]{0,15})$'")
            for src_id in ("037", "-1", "x")
        ),
        ("9007199254740992", "the src_id 9007199254740992 is above 2^53 - 1"),
    ],
)
def test_the_src_id_values_of_a_release_are_canonical(
    src_id: str, message: str
) -> None:
    """The caller gives them as the lock records them."""
    with pytest.raises(ValidationError) as caught:
        Listed(chembl_src_ids=(src_id,))
    assert validation_message(caught.value, "listed") == (
        f"chembl_src_ids[0]: {message}"
    )


def test_a_chembl_recipe_records_the_source_filter_of_a_query() -> None:
    """The query's record gains `source_column` and `sources`."""
    recipe = parse_recipe(
        'name = "r"\nversion = "1"\n[[source]]\nid = "chembl"\nrelease = "37"\n'
        '[[source.select.query]]\nname = "q"\nsql = "SELECT 1"\n'
        'id_prefix = "chembl.q"\nkey = ["activity_id"]\nsource_column = "src_id"\n'
        "sources = { include = [1] }\ncolumns = [\n"
        '  { name = "activity_id", type = "int", nullable = false },\n'
        '  { name = "src_id", type = "int" },\n]\n'
    )
    (source,) = normalize_recipe(
        recipe, {}, None, Listed(chembl_src_ids=SRC_IDS)
    ).sources
    (query,) = _options(source)["queries"]
    assert (query["source_column"], query["sources"]) == (
        "src_id",
        {"exclude": None, "include": ["1"]},
    )
