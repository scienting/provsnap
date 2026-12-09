# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the rendering guard in `tests/_guards/rendering.py`."""

from pathlib import Path, PurePosixPath

import pytest

from _guards.rendering import (
    RULE,
    built_page,
    built_structure,
    find_rendering_violations,
    first_difference,
    main,
    source_structure,
)
from _guards.synthetic import write_tree

_NESTED = "# Title\n\n- One.\n    - Two.\n- Three.\n"
_NESTED_HTML = "<ul><li>One.<ul><li>Two.</li></ul></li><li>Three.</li></ul>"
_FLAT_HTML = "<ul><li>One.</li><li>Two.</li><li>Three.</li></ul>"


def _page(body: str) -> str:
    return (
        '<html><nav><ul><li>menu</li></ul></nav><article class="md-content__inner '
        f'md-typeset"><h1>Title</h1>{body}</article><footer><ul></ul></footer></html>'
    )


def test_the_source_structure_lists_blocks_with_their_lines() -> None:
    """Lists, items, headings, and code blocks are listed in document order."""
    elements = source_structure("# Title\n\n- One.\n\n  ```text\n  x\n  ```\n")
    assert [(element.tag, element.line) for element in elements] == [
        ("h1", 1),
        ("/h1", 1),
        ("ul", 3),
        ("li", 3),
        ("pre", 5),
        ("/pre", 5),
        ("/li", 5),
        ("/ul", 5),
    ]


def test_the_built_structure_reads_only_the_article() -> None:
    """The navigation and footer around the article are not part of the page."""
    assert built_structure(_page(_NESTED_HTML)) == [
        "h1",
        "/h1",
        "ul",
        "li",
        "ul",
        "li",
        "/li",
        "/ul",
        "/li",
        "li",
        "/li",
        "/ul",
    ]


def test_the_built_structure_leaves_out_generated_api_docs() -> None:
    """A mkdocstrings element is dropped with everything nested inside it."""
    generated = '<div class="doc doc-object"><div><h2>f</h2></div><ul></ul></div>'
    assert built_structure(_page(f"{generated}<table></table>")) == [
        "h1",
        "/h1",
        "table",
        "/table",
    ]


def test_an_unclosed_generated_element_drops_the_rest() -> None:
    """Without its closing tag, the generated element runs to the end."""
    assert built_structure(_page('<div class="doc doc-object"><ul>')) == ["h1", "/h1"]


def test_a_page_without_an_article_has_no_structure() -> None:
    """A file that is not a Zensical page yields nothing to compare."""
    assert built_structure("<html><ul></ul></html>") == []


def test_matching_structures_have_no_difference() -> None:
    """The same tags in the same order agree."""
    source = source_structure(_NESTED)
    assert first_difference(source, built_structure(_page(_NESTED_HTML))) is None


def test_a_flattened_list_differs_at_the_nested_item() -> None:
    """A list that Python-Markdown did not nest differs at its first item."""
    source = source_structure(_NESTED)
    assert first_difference(source, built_structure(_page(_FLAT_HTML))) == 4


@pytest.mark.parametrize(
    ("built", "line"),
    [
        (["h1", "/h1"], 1),
        (["h1", "/h1", "ul", "li", "/li", "/ul", "p"], 3),
    ],
)
def test_a_length_difference_points_at_the_last_shared_element(
    built: list[str], line: int
) -> None:
    """Fewer or more built tags differ at the last element both have."""
    source = source_structure("# Title\n\n- One.\n")
    assert first_difference(source, built) == line


def test_an_empty_source_differs_from_a_nonempty_page() -> None:
    """A page built with structure from an empty source differs at line 1."""
    assert first_difference([], ["ul"]) == 1


@pytest.mark.parametrize(
    ("page", "built"),
    [
        ("index.md", "index.html"),
        ("api.md", "api/index.html"),
        ("spec/README.md", "spec/index.html"),
        ("spec/lock-v1.md", "spec/lock-v1/index.html"),
        ("adr/index.md", "adr/index.html"),
    ],
)
def test_each_page_maps_to_its_directory_url(page: str, built: str) -> None:
    """Zensical writes each page as an `index.html` in a directory of its own."""
    assert built_page(Path("site"), PurePosixPath(page)) == Path("site") / built


def _project(root: Path, pages: dict[str, str], built: dict[str, str]) -> Path:
    tree = {f"docs/{name}": text for name, text in pages.items()}
    tree |= {f"build/docs/{name}": text for name, text in built.items()}
    tree["zensical.toml"] = '[project]\ndocs_dir = "docs"\nsite_dir = "build/docs"\n'
    write_tree(root, tree)
    return root


def test_a_site_that_matches_its_sources_passes(tmp_path: Path) -> None:
    """Every page that agrees with its source gives no violation."""
    root = _project(
        tmp_path,
        {"index.md": _NESTED, "adr/index.md": "# Title\n"},
        {"index.html": _page(_NESTED_HTML), "adr/index.html": _page("")},
    )
    assert find_rendering_violations(root / "docs", root / "build/docs") == []
    assert main([str(root / "zensical.toml")]) == 0


def test_a_flattened_page_and_a_missing_page_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A page built with another structure, or not built, is a violation."""
    root = _project(
        tmp_path,
        {"index.md": _NESTED, "missing.md": "# Title\n"},
        {"index.html": _page(_FLAT_HTML)},
    )
    violations = find_rendering_violations(root / "docs", root / "build/docs")
    assert [(str(v.path), v.line, v.rule) for v in violations] == [
        ("docs/index.md", 4, RULE),
        ("docs/missing.md", None, RULE),
    ]
    assert main([str(root / "zensical.toml")]) == 1
    assert capsys.readouterr().out.startswith(f"docs/index.md:4: {RULE}: ")
