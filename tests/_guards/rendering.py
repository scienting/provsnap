# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The rendering guard: the docs site and GitHub give each page the same structure.

GitHub renders Markdown as CommonMark, and Zensical renders it with
Python-Markdown, which reads some text differently and says nothing about it.
Python-Markdown nests a block inside a list item only when the block is
indented four spaces per level. It also lets a list marker continue a paragraph
instead of ending it, and it joins a bullet list and an ordered list that
follow each other. A page written for one would look broken in the other.

Rule `rendering-structure`, checked after `zensical build`: for every Markdown
page under `docs/`, the sequence of block elements that CommonMark gives the
source (lists, list items, code blocks, tables, block quotes, and headings)
equals the sequence in the page that Zensical built. The violation names the
source line where the two first differ. The usual fix is to indent the nested
block by four spaces per level, or to put a blank line before the list item or
list.

Output that mkdocstrings generates from docstrings, in `div.doc-object`
elements, is left out, since its source is Python, not the page.
"""

import argparse
import re
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from markdown_it import MarkdownIt

from _guards.syntax import Violation, sort_violations

RULE = "rendering-structure"
"""The name of the rule this guard checks."""

_BLOCK_TAGS = frozenset(
    {"ul", "ol", "li", "table", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_CODE_TOKENS = frozenset({"fence", "code_block"})
_HTML_TAG = re.compile(r"<(/?)(ul|ol|li|pre|table|blockquote|h[1-6])\b")
_ARTICLE = re.compile(
    r'<article class="md-content__inner md-typeset">(.*)</article>', re.DOTALL
)
_GENERATED = '<div class="doc doc-object'
_DIV = re.compile(r"<(/?)div\b")


@dataclass(frozen=True, slots=True)
class _Element:
    """One opening or closing block tag, and the source line it comes from."""

    tag: str
    line: int


def source_structure(text: str) -> list[_Element]:
    """Return the block elements that CommonMark gives a Markdown page.

    Args:
        text: The page's Markdown source.

    Returns:
        Each opening and closing tag, in document order, with its 1-based line.
        A code block counts as `pre` and `/pre`.
    """
    elements: list[_Element] = []
    line = 1
    for token in MarkdownIt("commonmark").enable("table").parse(text):
        if token.map is not None:
            line = token.map[0] + 1
        if token.type in _CODE_TOKENS:
            elements += [_Element("pre", line), _Element("/pre", line)]
        elif token.block and token.nesting != 0 and token.tag in _BLOCK_TAGS:
            tag = token.tag if token.nesting > 0 else f"/{token.tag}"
            elements.append(_Element(tag, line))
    return elements


def _without_generated(html: str) -> str:
    # Drop each element that mkdocstrings generated, with everything inside it.
    while (start := html.find(_GENERATED)) != -1:
        depth = 0
        for match in _DIV.finditer(html, start):
            depth += -1 if match.group(1) else 1
            if depth == 0:
                html = html[:start] + html[match.end() :]
                break
        else:
            return html[:start]
    return html


def built_structure(html: str) -> list[str]:
    """Return the block tags of the content of a page that Zensical built.

    Args:
        html: The built HTML page.

    Returns:
        Each opening and closing tag of the page's article, in document order,
        without the elements that mkdocstrings generated.
    """
    article = _ARTICLE.search(html)
    content = _without_generated(article.group(1) if article else "")
    return [match.group(1) + match.group(2) for match in _HTML_TAG.finditer(content)]


def first_difference(source: list[_Element], built: list[str]) -> int | None:
    """Return the source line where two structures first differ.

    Args:
        source: The structure of the Markdown source.
        built: The structure of the built page.

    Returns:
        The 1-based line of the first source element that differs, or of the
        last one if the built page has fewer or more, or `None` if they agree.
    """
    for element, tag in zip(source, built, strict=False):
        if element.tag != tag:
            return element.line
    if len(source) == len(built):
        return None
    return source[min(len(source), len(built)) - 1].line if source else 1


def built_page(site: Path, page: PurePosixPath) -> Path:
    """Return where Zensical writes a page, with directory URLs.

    Args:
        site: The built site's directory.
        page: The page's path relative to the docs directory.

    Returns:
        The built HTML file.
    """
    stem = page.with_suffix("")
    folder = stem.parent if stem.name in {"index", "README"} else stem
    return site / folder / "index.html"


def find_rendering_violations(docs: Path, site: Path) -> list[Violation]:
    """Compare every page under a docs directory with its built page.

    Args:
        docs: The docs directory.
        site: The directory that Zensical built from it.

    Returns:
        One violation for each page whose structures differ or that was not
        built, sorted.
    """
    violations: list[Violation] = []
    for path in sorted(docs.rglob("*.md")):
        page = PurePosixPath(path.relative_to(docs).as_posix())
        name = PurePosixPath(docs.name) / page
        built = built_page(site, page)
        if not built.is_file():
            message = f"Zensical built no page at {built}"
            violations.append(Violation(name, None, RULE, message))
            continue
        line = first_difference(
            source_structure(path.read_text(encoding="utf-8")),
            built_structure(built.read_text(encoding="utf-8")),
        )
        if line is not None:
            message = (
                "the docs site and CommonMark read this block differently; indent "
                "a nested block four spaces per level, or add a blank line before it"
            )
            violations.append(Violation(name, line, RULE, message))
    return sort_violations(violations)


def _directories(config: Path) -> tuple[Path, Path]:
    project = tomllib.loads(config.read_text(encoding="utf-8"))["project"]
    docs = str(project.get("docs_dir", "docs"))
    site = str(project.get("site_dir", "site"))
    return config.parent / docs, config.parent / site


def main(argv: Sequence[str] | None = None) -> int:
    """Check the site built from the directories that `zensical.toml` names.

    Args:
        argv: The command-line arguments, without the program name.

    Returns:
        The exit status: 0 if every page agrees, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        prog="python -m _guards.rendering", description=__doc__.split("\n")[0]
    )
    parser.add_argument("config", nargs="?", type=Path, default=Path("zensical.toml"))
    docs, site = _directories(parser.parse_args(argv).config)
    violations = find_rendering_violations(docs, site)
    sys.stdout.writelines(f"{violation}\n" for violation in violations)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
