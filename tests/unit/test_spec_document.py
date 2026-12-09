# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The specification text cites every known-answer vector, and only real ones.

`docs/spec/lock-v1.md` names its vectors on lines that start with
`Vector:` or `Vectors:`, each name in backticks. A name that ends in
`*` cites every vector whose id starts with the text before the `*`; no
other wildcard exists. Each vector must be cited under the numbered heading
of its own `section`, outside fenced code blocks.
"""

import json
import re
from pathlib import Path

DOCS_SPEC = Path(__file__).resolve().parents[2] / "docs" / "spec"
"""The directory that holds the specification and its vectors."""

SPECIFICATION = DOCS_SPEC / "lock-v1.md"
"""The specification text."""

VECTORS_FILE = DOCS_SPEC / "lock-v1-vectors.json"
"""The known-answer vectors."""

_CITATION_LINE = re.compile(r"(?:- )?(?:\*\*)?Vectors?(?:\*\*)?:")
_NAME = re.compile(r"`([^`]+)`")
_HEADING = re.compile(r"#{1,6} ")
_NUMBERED_HEADING = re.compile(r"#{1,6} ([0-9]+(?:\.[0-9]+)*)[ .]")


def _vector_ids() -> list[str]:
    """Return the id of every vector, in the file's order."""
    document = json.loads(VECTORS_FILE.read_text(encoding="ascii"))
    return [vector["id"] for vector in document["vectors"]]


def _citations(text: str) -> list[str]:
    """Return every vector name that the citation lines of a text give."""
    return [
        name
        for line in text.splitlines()
        if _CITATION_LINE.match(line.strip())
        for name in _NAME.findall(line)
    ]


def _citations_by_section(text: str) -> list[tuple[str | None, str]]:
    """Return each citation with the number of the heading it sits under.

    Lines inside fenced code blocks are skipped, so a shell comment is never
    read as a heading. An unnumbered heading, such as an appendix, gives None.
    """
    section: str | None = None
    fenced = False
    found: list[tuple[str | None, str]] = []
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if _HEADING.match(line):
            numbered = _NUMBERED_HEADING.match(line)
            section = str(numbered.group(1)) if numbered else None
            continue
        if _CITATION_LINE.match(line.strip()):
            found.extend((section, name) for name in _NAME.findall(line))
    return found


def _cited(citation: str, ids: list[str]) -> list[str]:
    """Return the ids that one citation names: one id, or all ids with a prefix."""
    if citation.endswith("*"):
        return [vector_id for vector_id in ids if vector_id.startswith(citation[:-1])]
    return [vector_id for vector_id in ids if vector_id == citation]


def test_the_vector_file_names_this_specification() -> None:
    """The vector file points at the specification beside it."""
    document = json.loads(VECTORS_FILE.read_text(encoding="ascii"))
    assert document["specification"] == SPECIFICATION.name
    assert SPECIFICATION.is_file()


def test_every_cited_vector_exists() -> None:
    """Each citation names at least one vector of the file."""
    ids = _vector_ids()
    citations = _citations(SPECIFICATION.read_text(encoding="utf-8"))
    assert citations
    assert [citation for citation in citations if not _cited(citation, ids)] == []


def test_every_vector_is_cited() -> None:
    """Each vector of the file is cited somewhere in the specification."""
    ids = _vector_ids()
    citations = _citations(SPECIFICATION.read_text(encoding="utf-8"))
    cited = {vector_id for citation in citations for vector_id in _cited(citation, ids)}
    assert [vector_id for vector_id in ids if vector_id not in cited] == []


def test_every_vector_is_cited_under_its_own_section() -> None:
    """Each vector is cited under the heading numbered with its `section`."""
    document = json.loads(VECTORS_FILE.read_text(encoding="ascii"))
    sections = {vector["id"]: vector["section"] for vector in document["vectors"]}
    ids = list(sections)
    placed: dict[str, set[str | None]] = {}
    for section, citation in _citations_by_section(
        SPECIFICATION.read_text(encoding="utf-8")
    ):
        for vector_id in _cited(citation, ids):
            placed.setdefault(vector_id, set()).add(section)
    misplaced = [
        vector_id
        for vector_id, section in sections.items()
        if section not in placed.get(vector_id, set())
    ]
    assert misplaced == []


def test_the_section_reader_skips_code_and_appendices() -> None:
    """Headings set the section; fenced lines and appendices do not count."""
    text = (
        "## 2. Encodings\n"
        "### 2.1 Digests\n"
        "Vectors: `a-one`.\n"
        "```text\n"
        "# 9.9 not a heading\n"
        "Vectors: `in-code`.\n"
        "```\n"
        "Vector: `a-two`.\n"
        "## Appendix A. Vectors\n"
        "Vector: `b-one`.\n"
    )
    assert _citations_by_section(text) == [
        ("2.1", "a-one"),
        ("2.1", "a-two"),
        (None, "b-one"),
    ]


def test_the_citation_reader_finds_names_and_prefixes() -> None:
    """The reader takes names only from citation lines, and expands a prefix."""
    text = (
        "Vectors: `a-one`, `b-*` (every b), `a-missing`.\n"
        "- **Vector:** `c-one`.\n"
        "Prose that mentions `a-two` is not a citation.\n"
    )
    assert _citations(text) == ["a-one", "b-*", "a-missing", "c-one"]
    ids = ["a-one", "a-two", "b-one", "b-two", "c-one"]
    assert _cited("b-*", ids) == ["b-one", "b-two"]
    assert _cited("a-missing", ids) == []
    assert _cited("a-one", ids) == ["a-one"]
