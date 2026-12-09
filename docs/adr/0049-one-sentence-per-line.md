# ADR 0049: One Sentence Per Line in Markdown

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Every Markdown file in the repository has one sentence per line, and a test in the gate fails on any line of prose that holds the end of one sentence and the start of the next.
Python source keeps wrapping its comments and docstrings at the line limit.
Markdown renders the line breaks inside a paragraph as spaces, so the rule leaves the rendered page unchanged while a diff of the source shows the sentences that changed, not the whole paragraph around them.
A fixer, `pixi run prose-fmt`, applies the rule in place.

## Context and Problem Statement

Our documentation is reviewed as diffs.
The decision records, the normative lock-file specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)), the README, `CONTRIBUTING.md`, and the changelog change only through reviewed commits, and in a specification one changed word can change what a conforming implementation must do.

That review reads source lines, and Markdown renders a soft line break inside a paragraph as a space, so where a paragraph's lines break does not change the rendered page.
The [CommonMark specification](https://spec.commonmark.org/0.31.2/) calls a line ending inside a paragraph that is not "preceded by two or more spaces or a backslash" a soft line break.
It says that "A soft line break may be rendered in HTML either as a line ending or as a space."

Where the lines break does change the diff.
`git diff` compares lines, so when prose is wrapped at a fixed width, a word added near the start of a paragraph moves every later line break, and the diff marks the rest of the paragraph as changed.
[Brandon Rhodes](https://rhodesmill.org/brandon/2012/one-sentence-per-line/) put the problem as a question: "Have you ever changed a few words at the beginning of a paragraph, only to discover that version control now thinks the whole text has changed?"
A line that holds one sentence lets a diff show the sentence that changed.

Python source is different.
[PEP 8](https://peps.python.org/pep-0008/) asks for a line limit ("Limit all lines to a maximum of 79 characters", with 72 for "docstrings or comments").
Ruff's [`E501`](https://docs.astral.sh/ruff/rules/line-too-long/) rule enforces one, by default "a limit of 88 characters for compatibility with Black and the Ruff formatter", which we keep.
Wrapping comments and docstrings at that limit is standard practice in code.

## Decision Drivers

- A change to the docs must show in a diff as the sentences that changed.
- The rendered page must not change.
- The rule must be checked by the gate, not by review.
- Following the rule must cost a writer little: a fixer must apply it.
- Python source keeps the conventions of Python code.
- The guard must not misread code, links, tables, or abbreviations as sentence ends.

## Prior Art and Market

The practice is old.
Brian Kernighan's "UNIX for Beginners" advised it in its section "Hints for Preparing Documents".
The first edition, Bell Labs Technical Memorandum 74-1273-18 of October 29, 1974, is [transcribed by Rhodes](https://rhodesmill.org/brandon/2012/one-sentence-per-line/) as telling writers to "type so subsequent editing will be easy" and to start each sentence on its own line.
It goes on: "Make lines short, and break lines at natural places, such as after commas and semicolons, rather than randomly."
The [second edition](https://www.tuhs.org/cgi-bin/utree.pl?file=V7/usr/doc/beginners/u3), dated October 2, 1978 and distributed with the Seventh Edition of UNIX, keeps the advice to "type so that subsequent editing will be easy" and to start each sentence on its own line.
It explains that most people change documents by "rewriting phrases" and by adding, deleting, and rearranging sentences, so "these precautions simplify any editing you have to do later."
Kernighan's advice also asks for short lines and breaks at clauses, which our rule does not.

Rhodes wrote the practice up in 2012, calling it "semantic linefeeds" and saying he had used it "for more than twenty years".
The [Semantic Line Breaks](https://sembr.org/) specification, by Mattt, turns the practice into rules: a semantic line break "MUST NOT alter the final rendered output of the document" and "MUST occur after a sentence".
It "SHOULD occur after an independent clause" and "MAY occur after a dependent clause", and the specification recommends "A maximum line length of 80 characters".
It states the benefit for collaborators: "a change to one sentence or clause shows up as a change to one line, rather than as a reflow of the entire paragraph."
The Asciidoctor project's [recommended practices](https://asciidoctor.org/docs/asciidoc-recommended-practices/), a page that calls itself "only a rough draft", also say "Don't wrap text at a fixed column width.
Instead, put each sentence on its own line, a technique called sentence per line", because "It prevents reflows".

The other common answer is to keep wrapping and read diffs differently.
Git's [`--word-diff`](https://git-scm.com/docs/git-diff) marks removed words as `[-removed-]` and added words as `{+added+}`, as its [documentation source](https://github.com/git/git/blob/master/Documentation/diff-options.adoc) writes them, working from "the same line-by-line diff" within each hunk, and the Semantic Line Breaks page itself suggests it "for better results".
A word diff helps a reader of one diff; review tools, merges, and blame still work by line.

| Convention | Line break rule | Maximum length | How it is checked |
| --- | --- | --- | --- |
| Kernighan, 1974 and 1978 | Each sentence on its own line; also short lines, broken after commas and semicolons | "Make lines short" | By hand |
| Semantic Line Breaks | MUST after a sentence; SHOULD after an independent clause; MAY after a dependent clause | 80 characters recommended | Not specified |
| Asciidoctor recommended practices | Each sentence on its own line | None stated | By hand |
| Fixed-width wrapping | At a column, wherever it falls | The column | Editors and formatters |
| Provsnap | Each sentence starts a line, and no line holds the end of one sentence and the start of the next | None | A test in the gate, with a fixer |

Readers of provsnap's rendered documentation never see these line breaks.
Contributors and reviewers do, and the rule is stated in `CONTRIBUTING.md` and applied by one command.

## Considered Options

1. One sentence per line in Markdown, enforced by a test, with Python wrapped at the line limit (chosen).
2. Wrapping Markdown at a fixed width.
3. One paragraph per line, with no wrapping.
4. One sentence per line in Python source as well.

## Decision Outcome

We chose one sentence per line in Markdown.
It keeps the rendered output unchanged, shows each change as the sentences that changed, is checked by the gate, and costs a writer one command; Python keeps its own convention.

### Rules

- Every Markdown file in the repository has one sentence per line.
  That covers the README, `CONTRIBUTING.md`, `CHANGELOG.md`, everything under `docs/` including the decision records and the specification text, and the README files of the tests.
- No line of prose holds the end of one sentence and the start of the next.
  A long sentence may still wrap onto further lines.
- In a list item or a block quote, each further sentence starts on a line of its own, indented to the item's text or kept inside the quote.
- Python source keeps wrapping its comments and docstrings at the line limit.
- A test in the gate enforces the rule.
  `tests/unit/test_conventions.py` runs the prose guard, `tests/_guards/prose.py`, over every Markdown file that git tracks.
- The guard checks the text of paragraphs, including those inside list items and block quotes.
  It skips code blocks, tables, HTML blocks and comments, headings, thematic breaks, front matter, link reference and footnote definitions, and the `::: name` lines with which `mkdocstrings` inserts API documentation, with their indented options.
- Punctuation inside inline code or a link destination never ends a sentence.
  Nor does the dot of a decimal or a version, an ellipsis, or an abbreviation on the guard's short allow-list, such as `e.g.`.
- `pixi run prose-fmt` reflows every tracked Markdown file in place.
  Its output passes the guard, a second run changes nothing, and the rendered document does not change.

### Consequences

- Good: a change to the docs shows in a diff as the sentences that changed.
- Good: the rule does not drift unseen, because a violation that the guard can see fails `pixi run check` like any other test.
- Bad: an abbreviation outside the allow-list, such as "approx.", ends a sentence when a word follows it, so writers spell it out.
- Bad: an abbreviation on the list never ends a sentence, so a sentence that ends with one is joined to the next and must be reworded.
- Bad: lines have no maximum length, so a long sentence makes a long line in an editor that does not wrap.
- Risk: the guard follows CommonMark's block structure only as far as the repository's files need.
  It errs toward leaving text alone: a line it cannot place in a paragraph is neither checked nor rewritten.

### Confirmation

- `tests/unit/test_conventions.py` runs the prose guard over every tracked Markdown file, and a second test in that file checks that the guard reads `README.md`, `CHANGELOG.md`, `docs/spec/lock-v1.md`, and more than 20 files in all, so a pass is not vacuous.
- `tests/unit/test_guard_prose.py` holds the guard's self-tests: lines with two sentences fail, each skipped construct is skipped, each allowed abbreviation passes, and the fixer is idempotent and its output passes the guard.
- `pixi run check` runs both in every test environment ([ADR 0045](0045-test-guards.md)).

## Pros and Cons of the Options

### One Sentence Per Line in Markdown, Python Wrapped

- Good, because a diff shows the sentences that changed, and the rendered page does not change.
- Good, because a test and a fixer make the rule cheap to follow.
- Bad, because a heuristic decides where a sentence ends, with a short allow-list of abbreviations.
- Neutral, because it requires a break after each sentence and does not require one after clauses, a subset of Semantic Line Breaks that Kernighan's advice goes beyond.

### Wrapping Markdown at a Fixed Width

- Good, because every line fits a narrow editor window.
- Bad, because a small edit can then rewrap the rest of its paragraph, and the diff shows the whole paragraph.

### One Paragraph Per Line, Never Wrapped

- Good, because there is nothing to check or reflow.
- Bad, because a one-word edit marks the whole paragraph as changed, and only `--word-diff` shows what moved.

### One Sentence Per Line in Python Source as Well

- Good, because one rule would cover all prose in the repository.
- Bad, because it departs from the standard practice of wrapping comments and docstrings at the line limit, and every Python file would need to be reflowed.
- We chose to keep wrapping in code, where it is standard practice.

## Open Questions and Further Research

- Does one sentence per line measurably shorten review?
  We could compare, over the next milestone, the number of changed lines and the review comments on docs changes against the history before the rule; we have no data yet (research priority: low).
- PEP 8 asks for 72 characters in docstrings and comments, while our limit is Ruff's 88 for all Python lines.
  We follow Ruff's default; whether to add a separate docstring limit is open (research priority: low).
- Sentence detection is a heuristic.
  A survey of the false positives and false negatives the guard meets as the docs grow, for example sentences that end in code or in an abbreviation, would show whether the allow-list needs to change (research priority: low).

## Related Decisions

- [ADR 0045](0045-test-guards.md): the prose guard is one of the test suite's guards.
- [ADR 0048](0048-docs-toolchain.md): the docs toolchain whose renderer joins soft line breaks.
- [ADR 0050](0050-grammar-and-spelling-with-harper.md): the grammar check that also reads every tracked Markdown file.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification whose diffs the rule keeps readable.

## References

1. [CommonMark Spec, Version 0.31.2](https://spec.commonmark.org/0.31.2/).
   John MacFarlane, 2024-01-28.
   Accessed 2026-11-28.
2. [Semantic Linefeeds](https://rhodesmill.org/brandon/2012/one-sentence-per-line/).
   Brandon Rhodes, April 3, 2012.
   Accessed 2026-11-28.
3. [PEP 8: Style Guide for Python Code](https://peps.python.org/pep-0008/).
   Guido van Rossum, Barry Warsaw, and Alyssa Coghlan, Python Software Foundation.
   Accessed 2026-11-28.
4. [line-too-long (E501)](https://docs.astral.sh/ruff/rules/line-too-long/).
   Astral, Ruff documentation.
   Accessed 2026-11-28.
5. [UNIX For Beginners, Second Edition](https://www.tuhs.org/cgi-bin/utree.pl?file=V7/usr/doc/beginners/u3).
   Brian W.
   Kernighan, Bell Laboratories, October 2, 1978, troff source in the Seventh Edition, The Unix Heritage Society archive.
   Accessed 2026-11-28.
6. [Semantic Line Breaks](https://sembr.org/).
   Mattt, undated.
   Accessed 2026-11-28.
7. [AsciiDoc Recommended Practices](https://asciidoctor.org/docs/asciidoc-recommended-practices/).
   Asciidoctor project, undated draft.
   Accessed 2026-11-28.
8. [git-diff Documentation](https://git-scm.com/docs/git-diff).
   Git project, Git 2.56.0.
   Accessed 2026-11-28.
9. [Documentation/diff-options.adoc](https://github.com/git/git/blob/master/Documentation/diff-options.adoc).
   Git project, master branch.
   Accessed 2026-11-28.
