# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""The prose guard: every Markdown file has one sentence per line.

A line that holds one sentence lets a diff show the sentence that changed,
not the whole paragraph around it. Python source still wraps its comments and
docstrings at the line limit; the rule is for Markdown only.

Rule `one-sentence-per-line`, checked over every `.md` file that git
tracks (`git ls-files '*.md'`): no line of prose holds the end of one
sentence and the start of the next. Prose is the text of a paragraph,
including a paragraph inside a list item or a block quote. A sentence may
still wrap over several lines.

These are not prose, and are skipped: fenced code (backtick and tilde
fences), indented code, tables (from a line that starts with `|` to the next
blank line), and HTML blocks and comments. The same holds for headings,
thematic breaks, front matter, link reference and footnote definitions, and
the `::: name` lines with which mkdocstrings inserts API documentation.

A sentence ends at `.`, `!`, or `?`, optionally followed by closing
quotes, brackets, `*`, or `_`, then whitespace, then the start of the
next sentence: a letter, a digit, an opening quote or bracket, `*`, `_`,
a backtick, or `![`. A sentence may start in lowercase, as one that starts
with "provsnap" does. None of these ends a sentence:

- Punctuation inside an inline code span, a link's destination, an autolink,
  or an inline HTML tag;
- The dot of a decimal, a version, or a section number, such as `3.12` or
  `RFC 8785 section 3.2.2`, since no whitespace follows it;
- An ellipsis (`...`), and an escaped `\.`;
- An abbreviation in `ABBREVIATIONS`, as written or with its first letter
  capitalized, so that `e.g.` and `E.g.` never end a sentence;
- A break after which the next sentence, at the start of its own line, would
  start a Markdown block instead of continuing the paragraph, as `1. ` or
  `* ` would.

`reflow` is the fixer, run over the repository by `pixi run prose-fmt`. It
joins the lines of each paragraph, then puts each sentence on a line of its
own. In a list item or a block quote, the later lines are indented to the
item's content column and keep the quote's `>`, and soft line breaks render
as spaces, so the rendered document does not change. The fixer keeps hard
line breaks, leaves everything that the guard skips as it is, and is
idempotent: its output passes the guard, and a second run changes nothing.

Limits. The parser follows CommonMark's block structure as far as these
files need, and errs toward leaving text alone: a line it cannot place in a
paragraph is neither checked nor rewritten. An abbreviation outside the list,
such as "approx.", ends a sentence when a word follows it; spell it out. One
in the list never ends a sentence, so a sentence that ends with one is
joined to the next; reword it. A paragraph that holds a tab, or in which a
code span crosses a line end beside whitespace, is checked but not
rewritten.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from _guards.syntax import Violation, sort_violations, tracked_files

RULE = "one-sentence-per-line"
"""The name of the guard's rule."""

ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.", "cf.", "et al.", "Fig.", "No.")
"""The abbreviations whose final dot never ends a sentence."""

_ABBREVIATION_FORMS = tuple(
    dict.fromkeys(
        form
        for abbreviation in ABBREVIATIONS
        for form in (abbreviation, abbreviation[0].upper() + abbreviation[1:])
    )
)

_MESSAGE = (
    "this line holds more than one sentence, and the next one starts at column"
    " {column}; put each sentence on its own line, or run `pixi run prose-fmt`"
)

_CLOSERS = frozenset(
    "\"')]}*_\N{RIGHT SINGLE QUOTATION MARK}\N{RIGHT DOUBLE QUOTATION MARK}"
)
_OPENERS = frozenset(
    "\"'([{*_`\N{LEFT SINGLE QUOTATION MARK}\N{LEFT DOUBLE QUOTATION MARK}"
)
_TERMINALS = re.compile(r"[.!?]+")
_GAP = " \t\n"

_TAB_STOP = 4
_CODE_INDENT = 4

# Block starts, matched at the start of a line's text inside its containers.
_QUOTE = re.compile(r" {0,3}>")
_BULLET = re.compile(r" {0,3}[-+*](?=[ \t]|$)")
_ORDERED = re.compile(r" {0,3}([0-9]{1,9})[.)](?=[ \t]|$)")
_THEMATIC_BREAK = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_ATX_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
_SETEXT_UNDERLINE = re.compile(r" {0,3}(?:=+|-+)[ \t]*$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*$")
_TABLE = re.compile(r" {0,3}\|")
_DELIMITER_ROW = re.compile(
    r" {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$"
)
_DEFINITION = re.compile(r" {0,3}\[(?:[^\]\\]|\\.)+\]:")
_FOOTNOTE = re.compile(r" {0,3}\[\^[^\]]+\]:")
_TITLE_START = ('"', "'", "(")
_AUTODOC = re.compile(r" {0,3}:::[ \t]+\S")
_HTML_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col"
    "|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure"
    "|footer|form|frame|frameset|h1|h2|h3|h4|h5|h6|head|header|hr|html|iframe"
    "|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p"
    "|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr"
    "|track|ul"
)
# An HTML block ends on the line that matches its end pattern, except that
# CommonMark's kinds 6 and 7 end before the next blank line.
_UNTIL_BLANK = re.compile(r"[ \t]*$")
_NO_CASE = re.IGNORECASE | re.ASCII
_HTML_BLOCKS = (
    (
        re.compile(r" {0,3}<(?:script|pre|style|textarea)(?:[ \t>]|$)", _NO_CASE),
        re.compile(r"</(?:script|pre|style|textarea)>", _NO_CASE),
    ),
    (re.compile(r" {0,3}<!--"), re.compile(r"-->")),
    (re.compile(r" {0,3}<\?"), re.compile(r"\?>")),
    (re.compile(r" {0,3}<![A-Za-z]"), re.compile(r">")),
    (re.compile(r" {0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (
        re.compile(rf" {{0,3}}</?(?:{_HTML_BLOCK_TAGS})(?:[ \t>]|/>|$)", _NO_CASE),
        _UNTIL_BLANK,
    ),
)
# The one kind of HTML block that cannot interrupt a paragraph.
_HTML_TAG_LINE = re.compile(
    r" {0,3}(?:<[A-Za-z][A-Za-z0-9-]*(?:[ \t][^<>]*)?/?>"
    r"|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)

_INLINE_TAG = re.compile(
    r"<!--.*?-->|</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>"
    r"|<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>|<[^\s<>@]+@[^\s<>]+>",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class _Marker:
    """A list item marker at the start of a line's text.

    Attributes:
        width: The offset of the item's content from the start of the text.
        empty: Whether nothing follows the marker on its line.
        interrupts: Whether the item could interrupt a paragraph: it is not
            empty, and it is a bullet or an ordered item numbered 1.
    """

    width: int
    empty: bool
    interrupts: bool


@dataclass(slots=True)
class _Container:
    """An open block quote or list item.

    Attributes:
        width: For a list item, the offset of its content from its parent's
            content; `None` for a block quote.
        has_content: Whether a list item has held a line that is not blank.
    """

    width: int | None
    has_content: bool = True

    @property
    def continuation(self) -> str:
        """The prefix of a line that continues this container."""
        return "> " if self.width is None else " " * self.width


@dataclass(slots=True)
class _Paragraph:
    """A paragraph: consecutive lines, each with a container prefix and text.

    Attributes:
        start: The 0-based index of its first line.
        prefix: Its first line up to its text: containers and indentation.
        continuation: The prefix that the fixer gives each later line.
        starts: Where each line's text starts once its containers are matched.
        offsets: Where each line's text starts after its indentation.
        rewritable: Whether the fixer may rewrite it: none of its lines holds
            a tab.
    """

    start: int
    prefix: str
    continuation: str
    starts: list[int]
    offsets: list[int]
    rewritable: bool


@dataclass(frozen=True, slots=True)
class _Break:
    """A sentence boundary inside a paragraph's text.

    Attributes:
        end: Where the earlier sentence ends, after its closing marks.
        start: Where the next sentence starts, after the whitespace.
    """

    end: int
    start: int


def find_prose_violations(root: Path) -> list[Violation]:
    """Check every tracked Markdown file for lines that hold two sentences.

    Args:
        root: The repository root, or the root of a synthetic git repository.

    Returns:
        A violation for each offending line, sorted by file and line.
    """
    violations = [
        Violation(path, line, RULE, _MESSAGE.format(column=column))
        for path in markdown_files(root)
        for line, column in find_sentence_breaks(
            (root / path).read_text(encoding="utf-8")
        )
    ]
    return sort_violations(violations)


def markdown_files(root: Path) -> list[PurePosixPath]:
    """List the Markdown files that git tracks.

    Args:
        root: A directory inside a git work tree, usually its root.

    Returns:
        The path of every tracked `.md` file under `root` that exists,
        relative to `root`, in order.

    Raises:
        RuntimeError: If git is missing, or `root` is not in a working tree.
    """
    return tracked_files(root, ("*.md",))


def find_sentence_breaks(text: str) -> list[tuple[int, int]]:
    """Find the prose lines of a Markdown text that hold more than one sentence.

    Args:
        text: The Markdown text.

    Returns:
        For each such line, in order, its 1-based number and the 1-based
        column of the text where its second sentence starts.
    """
    lines, tabs = _expand(text)
    found: list[tuple[int, int]] = []
    for paragraph in _parse(lines, tabs):
        contents = _contents(lines, paragraph)
        joined = "\n".join(contents)
        breaks = _accept(joined, _candidates(joined))
        seen: set[int] = set()
        for found_break in breaks:
            index = joined.count("\n", 0, found_break.start)
            if index in seen:
                continue
            seen.add(index)
            column = found_break.start - (joined.rfind("\n", 0, found_break.start) + 1)
            found.append(
                (
                    paragraph.start + index + 1,
                    paragraph.offsets[index] + column + 1,
                )
            )
    return found


def reflow(text: str) -> str:
    """Put each sentence of a Markdown text's prose on a line of its own.

    Args:
        text: The Markdown text.

    Returns:
        The text with each paragraph's lines joined and split at its
        sentences. Everything outside paragraphs is unchanged.
    """
    lines, tabs = _expand(text)
    output = text.split("\n")
    for paragraph in reversed(_parse(lines, tabs)):
        if not paragraph.rewritable:
            continue
        rewritten = _reflow_paragraph(lines, paragraph)
        if rewritten is not None:
            end = paragraph.start + len(paragraph.offsets)
            output[paragraph.start : end] = rewritten
    return "\n".join(output)


def fix_prose(root: Path) -> list[PurePosixPath]:
    """Reflow every tracked Markdown file in place.

    Args:
        root: The repository root, or the root of a synthetic git repository.

    Returns:
        The files that changed, relative to `root`, in order.
    """
    changed: list[PurePosixPath] = []
    for path in markdown_files(root):
        file = root / path
        text = file.read_text(encoding="utf-8")
        rewritten = reflow(text)
        if rewritten != text:
            file.write_text(rewritten, encoding="utf-8")
            changed.append(path)
    return changed


def main(argv: Sequence[str] | None = None) -> int:
    """Reflow the tracked Markdown files, then report what the guard still finds.

    Args:
        argv: The arguments after the program name; `sys.argv` when omitted.

    Returns:
        0 if every file passes the guard afterward, otherwise 1.
    """
    parser = argparse.ArgumentParser(
        prog="prose-fmt",
        description="Put one sentence on each line of every tracked Markdown file.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=Path(),
        help="the repository root; the current directory when omitted",
    )
    root = Path(parser.parse_args(argv).root)
    for path in fix_prose(root):
        sys.stdout.write(f"reflowed {path}\n")
    remaining = find_prose_violations(root)
    for violation in remaining:
        sys.stderr.write(f"{violation}\n")
    return 1 if remaining else 0


def _expand(text: str) -> tuple[list[str], list[bool]]:
    raw = text.split("\n")
    return [line.expandtabs(_TAB_STOP) for line in raw], ["\t" in line for line in raw]


def _blank(text: str) -> bool:
    return not text.strip(" \t")


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" "))


def _list_marker(text: str) -> _Marker | None:
    if _THEMATIC_BREAK.match(text):
        return None
    match = _BULLET.match(text) or _ORDERED.match(text)
    if match is None:
        return None
    after = text[match.end() :]
    if _blank(after):
        return _Marker(match.end() + 1, empty=True, interrupts=False)
    spaces = _indent(after)
    width = match.end() + (1 if spaces > _CODE_INDENT else spaces)
    number = match.group(1) if match.re is _ORDERED else None
    return _Marker(width, empty=False, interrupts=number in {None, "1"})


def _fence(text: str) -> tuple[str, int] | None:
    match = _FENCE.match(text)
    if match is None:
        return None
    marker, info = str(match.group(1)), str(match.group(2))
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _closes(text: str, fence: tuple[str, int]) -> bool:
    match = _FENCE_CLOSE.match(text)
    if match is None:
        return False
    marker = str(match.group(1))
    return marker[0] == fence[0] and len(marker) >= fence[1]


def _html_block(text: str) -> re.Pattern[str] | None:
    for start, end in _HTML_BLOCKS:
        if start.match(text):
            return end
    return None


def _single_line_block(text: str) -> bool:
    return bool(
        _ATX_HEADING.match(text) or _THEMATIC_BREAK.match(text) or _AUTODOC.match(text)
    )


def _interrupts(text: str) -> bool:
    # Whether a line's text, in the containers of an open paragraph, starts a
    # block that ends the paragraph. This errs toward `True`: a paragraph split in
    # two keeps the line break between the halves, so nothing changes.
    if _indent(text) >= _CODE_INDENT:
        return False
    if (
        _QUOTE.match(text)
        or _fence(text)
        or _TABLE.match(text)
        or _FOOTNOTE.match(text)
        or _single_line_block(text)
        or _html_block(text)
    ):
        return True
    marker = _list_marker(text)
    return marker is not None and marker.interrupts


def _starts_block(text: str) -> bool:
    # Whether a line's text starts a block outside the paragraph before it,
    # for a lazy line that has lost a container's prefix, or for a line that
    # the fixer writes.
    if _interrupts(text) or _list_marker(text) is not None:
        return True
    return bool(_SETEXT_UNDERLINE.match(text)) or (
        "|" in text and bool(_DELIMITER_ROW.match(text))
    )


class _Parser:
    """A line-by-line reader of CommonMark's block structure, for paragraphs."""

    def __init__(self) -> None:
        self.stack: list[_Container] = []
        self.paragraphs: list[_Paragraph] = []
        self.paragraph: _Paragraph | None = None
        # The open leaf block other than a paragraph: `"fence"`, `"html"`,
        # `"indented"`, `"table"`, or `"definition"`, or `""` for none.
        self.leaf = ""
        self.fence = ("`", 3)
        self.html_end = _UNTIL_BLANK

    def feed(self, index: int, line: str, *, tab: bool) -> None:
        """Read one line.

        Args:
            index: The line's 0-based index.
            line: The line, with its tabs expanded.
            tab: Whether the line held a tab.
        """
        matched, position = self._match(line)
        rest = line[position:]
        if not _blank(rest):
            for container in self.stack[:matched]:
                container.has_content = True
        if matched == len(self.stack):
            if self._continue_leaf(rest):
                return
        elif (
            self.paragraph is not None and not _blank(rest) and not _starts_block(rest)
        ):
            # A lazy continuation line of the open paragraph.
            self._add(position + _indent(rest), position, tab=tab)
            return
        else:
            del self.stack[matched:]
            self._close()
        position = self._open(line, position)
        rest = line[position:]
        if _blank(rest):
            self._close()
        elif self.paragraph is None or not self._extend(rest, position, tab=tab):
            self._close()
            self._start(index, line, position, tab=tab)

    def finish(self) -> list[_Paragraph]:
        """Close the open blocks.

        Returns:
            Every paragraph read, in order.
        """
        self._close()
        return self.paragraphs

    def _match(self, line: str) -> tuple[int, int]:
        # How many open containers the line continues, and where its text
        # starts inside them.
        position = 0
        for count, container in enumerate(self.stack):
            rest = line[position:]
            if container.width is None:
                match = _QUOTE.match(rest)
                if match is None:
                    return count, position
                position += match.end()
                if line.startswith(" ", position):
                    position += 1
            elif _blank(rest):
                if not container.has_content:
                    return count, position
                position = len(line)
            elif _indent(rest) >= container.width:
                position += container.width
            else:
                return count, position
        return len(self.stack), position

    def _continue_leaf(self, rest: str) -> bool:
        # Whether the open leaf block other than a paragraph takes the line.
        leaf = self.leaf
        if leaf == "fence":
            if _closes(rest, self.fence):
                self.leaf = ""
            return True
        if leaf == "html":
            if self.html_end is _UNTIL_BLANK:
                if _blank(rest):
                    self.leaf = ""
                    return False
            elif self.html_end.search(rest):
                self.leaf = ""
            return True
        if leaf == "table" and not _blank(rest):
            return True
        if leaf == "indented" and _indent(rest) >= _CODE_INDENT:
            return True
        self.leaf = ""
        return leaf == "definition" and rest.lstrip(" ").startswith(_TITLE_START)

    def _open(self, line: str, position: int) -> int:
        # Open the block quotes and list items that start at the position,
        # and return where the line's text starts inside them.
        while True:
            rest = line[position:]
            indent = _indent(rest)
            if indent >= _CODE_INDENT:
                return position
            if rest.startswith(">", indent):
                self._close()
                position += indent + 1
                if line.startswith(" ", position):
                    position += 1
                self.stack.append(_Container(None))
                continue
            marker = _list_marker(rest)
            if marker is None or (self.paragraph is not None and not marker.interrupts):
                return position
            self._close()
            self.stack.append(_Container(marker.width, has_content=not marker.empty))
            position = min(position + marker.width, len(line))

    def _extend(self, rest: str, position: int, *, tab: bool) -> bool:
        # Whether the line continues the open paragraph, which it may also
        # turn into a setext heading or a table.
        paragraph = self.paragraph
        if paragraph is None:
            return False
        if _SETEXT_UNDERLINE.match(rest):
            self.paragraph = None
            return True
        if "|" in rest and _DELIMITER_ROW.match(rest):
            # The paragraph's last line is a table's header row.
            paragraph.starts.pop()
            paragraph.offsets.pop()
            if not paragraph.offsets:
                self.paragraph = None
            self._close()
            self.leaf = "table"
            return True
        if _interrupts(rest):
            return False
        self._add(position + _indent(rest), position, tab=tab)
        return True

    def _start(self, index: int, line: str, position: int, *, tab: bool) -> None:
        rest = line[position:]
        indent = _indent(rest)
        fence = _fence(rest)
        html_end = _html_block(rest) or (
            _UNTIL_BLANK if _HTML_TAG_LINE.match(rest) else None
        )
        if indent >= _CODE_INDENT:
            self.leaf = "indented"
        elif fence is not None:
            self.leaf, self.fence = "fence", fence
        elif html_end is not None:
            done = html_end is not _UNTIL_BLANK and html_end.search(rest) is not None
            self.leaf, self.html_end = ("" if done else "html"), html_end
        elif _TABLE.match(rest):
            self.leaf = "table"
        elif _DEFINITION.match(rest):
            self.leaf = "definition"
        elif not _single_line_block(rest):
            continuation = "".join(container.continuation for container in self.stack)
            offset = position + indent
            self.paragraph = _Paragraph(
                index,
                line[:offset],
                continuation,
                [position],
                [offset],
                rewritable=not tab,
            )

    def _add(self, offset: int, start: int, *, tab: bool) -> None:
        paragraph = self.paragraph
        if paragraph is not None:
            paragraph.starts.append(start)
            paragraph.offsets.append(offset)
            paragraph.rewritable = paragraph.rewritable and not tab

    def _close(self) -> None:
        if self.paragraph is not None:
            self.paragraphs.append(self.paragraph)
            self.paragraph = None
        self.leaf = ""


def _parse(lines: list[str], tabs: list[bool]) -> list[_Paragraph]:
    parser = _Parser()
    first = 0
    if lines and lines[0].rstrip(" \t") == "---":
        closing = next(
            (
                index
                for index, line in enumerate(lines[1:], start=1)
                if line.rstrip(" \t") in {"---", "..."}
            ),
            None,
        )
        if closing is not None:
            first = closing + 1
    for index in range(first, len(lines)):
        parser.feed(index, lines[index], tab=tabs[index])
    return parser.finish()


def _contents(lines: list[str], paragraph: _Paragraph) -> list[str]:
    return [
        lines[paragraph.start + index][offset:]
        for index, offset in enumerate(paragraph.offsets)
    ]


def _protected(text: str) -> tuple[bytearray, dict[int, int]]:
    # Which characters sit inside a code span, a link's destination, an
    # autolink, or an inline HTML tag, and where each link destination that
    # starts at an index ends.
    mask = bytearray(len(text))
    destinations: dict[int, int] = {}
    index = 0
    while index < len(text):
        end = None
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == "`":
            end, closed = _code_span(text, index)
            if not closed:
                index = end
                continue
        elif text.startswith("](", index):
            end = _destination_end(text, index + 1)
            if end is not None:
                destinations[index + 1] = end
                index += 1
        elif text[index] == "<":
            match = _INLINE_TAG.match(text, index)
            end = match.end() if match else None
        if end is None:
            index += 1
            continue
        mask[index:end] = b"\x01" * (end - index)
        index = end
    return mask, destinations


def _code_span(text: str, start: int) -> tuple[int, bool]:
    # The end of the code span that opens at a backtick, and whether it
    # closes; an unclosed run of backticks is literal text.
    run = start
    while run < len(text) and text[run] == "`":
        run += 1
    length = run - start
    search = run
    while (found := text.find("`", search)) >= 0:
        close = found
        while close < len(text) and text[close] == "`":
            close += 1
        if close - found == length:
            return close, True
        search = close
    return run, False


def _destination_end(text: str, opening: int) -> int | None:
    # The end of an inline link's destination and title, which open with the
    # parenthesis at the index.
    depth = 0
    index = opening
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _abbreviation(text: str, end: int) -> bool:
    # Whether the text before the index ends with an allowed abbreviation that
    # starts a word.
    for form in _ABBREVIATION_FORMS:
        start = end - len(form)
        if (
            start >= 0
            and text.startswith(form, start)
            and (start == 0 or not text[start - 1].isalnum())
        ):
            return True
    return False


def _escaped(text: str, index: int) -> bool:
    backslashes = len(text[:index]) - len(text[:index].rstrip("\\"))
    return backslashes % 2 == 1


def _starts_sentence(text: str, index: int) -> bool:
    char = text[index]
    return char.isalnum() or char in _OPENERS or text.startswith("![", index)


def _candidates(text: str) -> list[_Break]:
    # Every sentence boundary within a line of the text, before the check
    # that the next sentence would not start a block.
    mask, destinations = _protected(text)
    found: list[_Break] = []
    for match in _TERMINALS.finditer(text):
        first, last = match.span()
        if any(mask[first:last]) or ".." in match.group() or _escaped(text, first):
            continue
        if text[last - 1] == "." and _abbreviation(text, last):
            continue
        end = last
        while end < len(text):
            if text[end] in _CLOSERS:
                end += 1
            elif end in destinations:
                end = destinations[end]
            else:
                break
        start = end
        while start < len(text) and text[start] in _GAP:
            start += 1
        if start == end or start == len(text) or "\n" in text[end:start]:
            continue
        if _starts_sentence(text, start):
            found.append(_Break(end, start))
    return found


def _accept(text: str, candidates: list[_Break]) -> list[_Break]:
    # The boundaries after which the next sentence, on a line of its own,
    # would not start a block. They are decided from the right, so that each
    # one sees the line that it would start, up to the next boundary.
    accepted: list[_Break] = []
    end = len(text)
    for candidate in reversed(candidates):
        newline = text.find("\n", candidate.start)
        limit = end if newline < 0 else min(end, newline)
        if not _starts_block(text[candidate.start : limit]):
            accepted.append(candidate)
            end = candidate.end
    accepted.reverse()
    return accepted


def _hard_break(text: str) -> bool:
    return text.endswith("  ") or (text.endswith("\\") and _escaped(text, len(text)))


def _join(lines: list[str], paragraph: _Paragraph) -> str | None:
    # The paragraph's text on one line, but for its hard breaks, which stay
    # `\n`. `None` if a code span crosses a line end beside whitespace,
    # which the renderers treat differently.
    contents = _contents(lines, paragraph)
    mask, _ = _protected("\n".join(contents))
    joined = contents[0]
    newline = len(contents[0])
    for index, content in enumerate(contents[1:], start=1):
        indented = paragraph.offsets[index] > paragraph.starts[index]
        if mask[newline]:
            if indented or joined.endswith((" ", "\t")):
                return None
            joined += " " + content
        elif _hard_break(joined):
            joined += "\n" + content
        else:
            joined = joined.rstrip(" \t") + " " + content
        newline += 1 + len(content)
    return joined.rstrip(" \t")


def _reflow_paragraph(lines: list[str], paragraph: _Paragraph) -> list[str] | None:
    # The paragraph's lines after the reflow, each with its prefix; `None` to
    # leave it.
    text = _join(lines, paragraph)
    if text is None:
        return None
    pieces: list[str] = []
    position = 0
    for found_break in _accept(text, _candidates(text)):
        pieces.append(text[position : found_break.end])
        position = found_break.start
    pieces.append(text[position:])
    rows = [row for piece in pieces for row in piece.split("\n")]
    return [paragraph.prefix + rows[0]] + [
        paragraph.continuation + row for row in rows[1:]
    ]


if __name__ == "__main__":
    raise SystemExit(main())
