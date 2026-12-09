# ADR 0048: The Docs Toolchain

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

We build the documentation with Zensical 0.1.3, configured in `zensical.toml`, with `mkdocstrings` 1.0.8 and `mkdocstrings-python` 2.0.11 for a hand-curated API reference, each pinned exactly.
The build runs as `zensical build --strict --clean` in the local gate, and a rendering guard then checks that every page has the same block structure on the site as CommonMark gives it on GitHub.
The guard exists because Zensical renders with Python-Markdown, which reads some Markdown differently from CommonMark without saying so.
We chose Zensical over Sphinx, our first choice, because it keeps the pages and the docstrings in Markdown with no reStructuredText inside them, and over Material for MkDocs, which is in maintenance mode with Zensical as its successor.

## Context and Problem Statement

Provsnap's documentation carries three things: the API reference for its stated public surface ([ADR 0011](0011-public-api-shape.md)), the normative lock-file specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)), and these architecture decision records (ADRs).
All three are built by the same gate as the code ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), so that none of them can drift out of the tree.
Every page is Markdown that must read correctly both on GitHub, which renders [GitHub Flavored Markdown, "a strict superset of CommonMark"](https://github.github.com/gfm/), and on the built site.

We checked the docs tools on 2026-11-28:

- [Zensical](https://zensical.org/docs/get-started/) "is written in Rust and Python, and is published as a Python package", and is built by the team behind Material for MkDocs.
  Version 0.1.3 was [released on PyPI on November 20, 2026](https://pypi.org/project/zensical/) under the MIT license, marked "4 - Beta"; we install it from conda-forge.
  Its [0.1.0 release notes](https://github.com/zensical/zensical/releases/tag/v0.1.0) say that "Zensical enters beta for the next three months" and that "we plan to move to stable after those three months".
  It has no 1.0 release.
- Zensical is [configured "via a `zensical.toml` file"](https://zensical.org/docs/setup/basics/), renders Markdown with Python-Markdown and `pymdown-extensions`, and runs `mkdocstrings`, whose [support arrived in version 0.0.11](https://zensical.org/compatibility/plugins/); its newsletter called that ["initial compatibility now, with a ground-up redesign coming in 2026"](https://mail.zensical.org/monthly/2025/11/).
- In [strict mode](https://zensical.org/docs/setup/validation/), Zensical fails the build when issues are found: "The build is aborted after reporting all issues, and the exit code is set to `1`".
  We found that this covers a link to a page or an anchor that does not exist, and that Zensical builds a page that the navigation leaves out without any warning.
- [`mkdocstrings-python`](https://mkdocstrings.github.io/python/) "uses Griffe to collect documentation from Python source code", and [Griffe](https://mkdocstrings.github.io/griffe/) can "Parse and visit a module file" by static analysis, so a docs build need not import provsnap.
- Python-Markdown reads some Markdown differently from CommonMark, and strict mode reports none of it.
  Its [own documentation](https://python-markdown.github.io/#differences) says that nested blocks in a list "must always be indented by at least four spaces (or one tab) for each level of nesting", where [CommonMark](https://spec.commonmark.org/0.31.2/) uses the position of the text after the list marker.
  It joins a bullet list and an ordered list that follow each other, where CommonMark says that "Changing the bullet or ordered list delimiter starts a new list".
  We also found that it lets a list marker continue a paragraph instead of ending it, where "In CommonMark, a list can interrupt a paragraph".

## Decision Drivers

- Pages and docstrings stay in one markup language, Markdown, with single-backtick inline code ([ADR 0043](0043-google-style-docstrings.md)).
- Every page reads the same on GitHub and on the built site.
- A broken link, an anchor that does not exist, or an orphan page fails the gate.
- The docs build needs no network access and never imports provsnap.
- The docs tools are maintained, and their versions cannot move the versions under test.
- The API reference documents exactly the public surface, not everything a tool can find.

## Prior Art and Market

The Python tools we compared fall into two families.
[Sphinx](https://www.sphinx-doc.org/en/master/changes/index.html) documents Python APIs with `autodoc` and [`napoleon`](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html), which "converts them to reStructuredText before Sphinx attempts to parse them".
[MyST-Parser](https://myst-parser.readthedocs.io/en/latest/) lets Sphinx read Markdown, in a syntax that "extends the CommonMark syntax specification".
Sphinx's `autodoc` still "is hard-coded to generate" reStructuredText, so "the special `eval-rst` directive needs to be used".
The MyST-Parser documentation recommends the `sphinx-autodoc2` extension instead, because `autodoc` "is not inherently compatible" with the Markdown that MyST-Parser reads.
Sphinx 9.2.0, [released in October 2026](https://pypi.org/project/Sphinx/), also requires Python 3.13 or later, after its changelog's "Drop Python 3.12 support".

MkDocs is the family built on Python-Markdown.
Its last stable release is [1.6.1, of 2024-08-30](https://www.mkdocs.org/about/release-notes/), and its maintainer [announced a version 2](https://github.com/mkdocs/mkdocs/discussions/4077) in January 2026.
The Material team, an interested party, [writes](https://squidfunk.github.io/mkdocs-material/blog/2026/02/18/mkdocs-2.0/) that "MkDocs 2.0 won't have a plugin system" and "is incompatible with Material for MkDocs".
[Material for MkDocs](https://github.com/squidfunk/mkdocs-material) "reaches end of life on May 5, 2027", with "Critical fixes and security updates" until then; its team's [announcement](https://squidfunk.github.io/mkdocs-material/blog/2025/11/05/zensical/) says "Feature development has ended" and presents Zensical as "Our modern successor".
[Zensical](https://zensical.org/docs/compatibility/mkdocs/) reads `mkdocs.yml` and "almost all settings", and its own TOML file.

For API reference in the MkDocs family, [`mkdocstrings`](https://mkdocstrings.github.io/) is the standard plugin.
Its homepage now reads "mkdocstrings is in maintenance mode!", and its author [joined Zensical's core team](https://pawamoy.github.io/posts/sunsetting-the-sponsorware-strategy/) in October 2025, promising to "keep maintaining mkdocstrings for something like a year at least".

Outside Python, [Docusaurus](https://docusaurus.io/docs) "is powered by React" and MDX and needs `Node.js` 20 or later, and [Jupyter Book 2](https://jupyterbook.org/) is built on the `mystmd` document engine, which ["needs `node` in order to run correctly"](https://mystmd.org/guide/installing).
Neither reads Python docstrings the way `autodoc` or `mkdocstrings` does, and both would add a JavaScript toolchain to a Python project.

| Tool | Markup | API reference from docstrings | Runtime | Status on 2026-11-28 |
| --- | --- | --- | --- | --- |
| Sphinx 9.2 with MyST-Parser | reStructuredText, or Markdown read by MyST-Parser with `eval-rst` for `autodoc` | `autodoc` and `napoleon`, by import | Python 3.13 or later | Maintained |
| MkDocs 1.6 with Material | Python-Markdown | `mkdocstrings` | Python | MkDocs without a stable release since August 2024; Material in maintenance until May 5, 2027 |
| Zensical 0.1 (ours) | Python-Markdown | `mkdocstrings`, by static analysis | Python and Rust | Beta since 0.1.0, November 5, 2026 |
| Docusaurus 3 | MDX | No built-in support for Python | `Node.js` 20 or later | Maintained |
| Jupyter Book 2 | Markdown read by `mystmd` | No built-in support for Python | `Node.js` | Maintained |

For someone evaluating provsnap, our choice keeps the specification and the API reference in the same reviewed tree as the code, built by the same gate.

## Considered Options

1. Zensical 0.1.3 with `mkdocstrings`, strict builds, and a CommonMark rendering guard (chosen).
2. Sphinx 9.2 with `myst-parser`, `autodoc`, `napoleon`, and `pydata-sphinx-theme`.
3. Material for MkDocs.
4. A Python-Markdown extension that nests lists at two spaces.

## Decision Outcome

We chose Zensical with the rendering guard.
It keeps pages and docstrings in Markdown with single backticks, and its strict build fails on broken links and anchors.
The `mkdocstrings` plugin reads `src/` statically, so the build needs neither provsnap nor the network, and the guard closes the gap between Python-Markdown and CommonMark that strict mode leaves open.
Sphinx with `autodoc` and `napoleon`, as first chosen, fails the first driver, and Material for MkDocs fails the maintenance driver.

### Rules

- The docs are built with Zensical 0.1.3, configured in `zensical.toml`, with `mkdocstrings` 1.0.8 and `mkdocstrings-python` 2.0.11 for the API reference.
  Each is pinned exactly.
- Docstrings are Markdown in Google style ([ADR 0043](0043-google-style-docstrings.md)), and inline code takes single backticks.
- The API reference is curated by hand.
  `docs/api.md` documents exactly the public surface, through a `::: provsnap` block that lists its members, rather than everything a tool can find.
- The navigation in `zensical.toml` lists every page.
  A test fails if a page under `docs/` is missing from it or listed twice, if a record is missing from the ADR index, or if a title in the index differs from the record's own.
- The build runs as `zensical build --strict --clean`, so a broken link or anchor fails it, and `--clean` rebuilds every page instead of reusing the build cache.
- After the build, a rendering guard parses every page as CommonMark, with `markdown-it-py` 4.3.0, and fails if the built page's lists, list items, code blocks, tables, block quotes, and headings differ from that structure.
  A block nested in a list item is indented four spaces per level, which both renderers read the same way.
- The theme loads no web fonts (`font = false`) and no analytics.
  The only link to another site in the built pages is the theme's credit to Zensical.
- The docs build links to no other project's docs, so it needs no network access.
- The docs environment is a tool environment on Python 3.14 that does not install provsnap, since `mkdocstrings` reads `src/` directly.
  Docstring examples are tested by `pytest --doctest-modules` on Python 3.12, not by the docs build.
- The normative lock-file specification lives under `docs/spec/` and is built by the same gate.

### Consequences

- Good: each of these fails the gate: a link to a missing page or anchor, a page missing from the navigation, a record missing from its index, and a page that the site and GitHub would structure differently.
- Good: the docs gate depends on no outside site.
  Names from Python and other libraries are not linked to those projects' docs; [`mkdocstrings`](https://mkdocstrings.github.io/) can load their inventories once the public surface grows enough to need it.
- Good: the specification and the code change in the same repository, under the same review.
- Good: the docs environment stays outside the solve groups, so its dependencies cannot move the versions under test.
- Bad: writers must indent nested blocks in lists by four spaces per level, which is more than CommonMark needs.
- Risk: Zensical is young and may change its configuration or its output.
  An upgrade is a change of its own, checked by the strict build and the rendering guard.
- Risk: `mkdocstrings` is in maintenance mode while Zensical plans its own API documentation, so the API reference may need to move to a new mechanism.
  We would notice when a Zensical release deprecates the plugin or a `mkdocstrings` release stops.

### Confirmation

- `pixi run docs` runs `zensical build --strict --clean` and then `python -m _guards.rendering`, in the `docs` environment, as a step of `pixi run check`.
- `tests/_guards/rendering.py` and its self-tests in `tests/unit/test_guard_rendering.py` check the block structure ([ADR 0045](0045-test-guards.md)).
- `tests/unit/test_docs_site.py` checks the navigation and the ADR index.
- `pixi.toml` pins `zensical`, `mkdocstrings`, `mkdocstrings-python`, and `markdown-it-py` with `==`, and defines `docs` as a tool environment without the default feature.

## Pros and Cons of the Options

### Zensical with `mkdocstrings` and a Rendering Guard

- Good, because pages and docstrings stay Markdown, with single backticks.
- Good, because strict mode fails on broken links and anchors, and `--clean` avoids a stale cache.
- Good, because it is maintained by the team that built Material for MkDocs, under MIT.
- Bad, because it is beta software at version 0.1, and its Python-Markdown renderer differs from CommonMark, which is why the guard exists.
- Bad, because its API documentation depends on `mkdocstrings`, now in maintenance mode.

### Sphinx 9.2 with Its Markdown and Docstring Extensions

As first chosen.

- Good, because it is mature, and `autodoc` documents Python APIs directly.
- Bad, because it placed reStructuredText inside the Markdown pages, in directives such as `automodule`, and in docstrings, whose inline code took double backticks.
- Bad, because Sphinx 9.2 needs Python 3.13 or later.
- We chose Zensical instead.

### Material for MkDocs

- Good, because it is mature and widely used, and Zensical reads its configuration.
- Bad, because it is in its final maintenance period, ending May 5, 2027, and Zensical is its successor.
- Bad, because it runs on MkDocs 1.x, which has had no stable release since August 2024.

### A Python-Markdown Extension That Nests Lists at Two Spaces

Such as [`mdx_truly_sane_lists`](https://github.com/radude/mdx_truly_sane_lists), whose `nested_indent` "Defaults to `2`".

- Good, because it would let lists nest at two spaces, as many writers expect.
- Bad, because it costs one more dependency in the docs environment.
- Bad, because four-space nesting reads the same in both renderers without it.

## Open Questions and Further Research

- `mkdocstrings` is in maintenance mode, and Zensical plans "a ground-up redesign" of API documentation.
  We need to know what replaces the `::: provsnap` block, when, and whether it still reads `src/` statically without importing provsnap.
  Following Zensical's road map and testing each preview against our API page would answer it before provsnap's 0.1 release (research priority: high).
- Zensical's [road map](https://zensical.org/roadmap/) lists "CommonMark compatibility" as a future item, while the [Material team](https://squidfunk.github.io/mkdocs-material/blog/2025/11/05/zensical/) says "we are now developing a Python Markdown-compatible parser".
  The rendering guard and the four-space rule could be relaxed if Zensical later renders CommonMark; until then they stay (research priority: medium).
- Zensical 0.1.4 was released on November 27, 2026, a week after our pin, and Zensical expects to leave beta about three months after 0.1.0.
  Each upgrade is a change of its own; we should decide whether to track every release or wait for the stable line (research priority: low).
- We have not measured how readers of scientific Python documentation, many of whom may know Sphinx sites better, find a Zensical site.
  A few informal sessions with prospective users would tell us whether navigation or search falls short (research priority: low).

## Related Decisions

- [ADR 0011](0011-public-api-shape.md): the public surface that the API reference documents.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the normative specification built by the same gate.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the tool environments outside the solve groups.
- [ADR 0043](0043-google-style-docstrings.md): Google-style docstrings in Markdown.
- [ADR 0045](0045-test-guards.md): the rendering guard and the inline-code guard.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the gate that builds the docs.
- [ADR 0049](0049-one-sentence-per-line.md) and [ADR 0050](0050-grammar-and-spelling-with-harper.md): the prose rules the docs also meet.

## References

1. [GitHub Flavored Markdown Spec, Version 0.29-gfm](https://github.github.com/gfm/).
   GitHub, 2019-04-06.
   Accessed 2026-11-28.
2. [Get started](https://zensical.org/docs/get-started/).
   Zensical documentation, undated.
   Accessed 2026-11-28.
3. [zensical on PyPI](https://pypi.org/project/zensical/).
   Zensical team, versions 0.1.3 (November 20, 2026) and 0.1.4 (November 27, 2026).
   Accessed 2026-11-28.
4. [Zensical 0.1.0: one year in, and we're just getting started](https://github.com/zensical/zensical/releases/tag/v0.1.0).
   Zensical team, November 5, 2026.
   Accessed 2026-11-28.
5. [Basics](https://zensical.org/docs/setup/basics/).
   Zensical documentation, undated.
   Accessed 2026-11-28.
6. [MkDocs plugins](https://zensical.org/compatibility/plugins/).
   Zensical documentation, undated.
   Accessed 2026-11-28.
7. [An incredible first month, Zensical Monthly, November 2025](https://mail.zensical.org/monthly/2025/11/).
   Zensical team, November 2025.
   Accessed 2026-11-28.
8. [Validation](https://zensical.org/docs/setup/validation/).
   Zensical documentation, undated.
   Accessed 2026-11-28.
9. [mkdocstrings-python](https://mkdocstrings.github.io/python/).
   Timothée Mazzucotelli and contributors, version 2.0.11.
   Accessed 2026-11-28.
10. [Griffe](https://mkdocstrings.github.io/griffe/).
    Timothée Mazzucotelli, undated.
    Accessed 2026-11-28.
11. [Python-Markdown: differences](https://python-markdown.github.io/#differences).
    The Python-Markdown Project, undated.
    Accessed 2026-11-28.
12. [CommonMark Spec, Version 0.31.2](https://spec.commonmark.org/0.31.2/).
    John MacFarlane, 2024-01-28.
    Accessed 2026-11-28.
13. [Sphinx changelog](https://www.sphinx-doc.org/en/master/changes/index.html).
    Sphinx developers, through 9.2.0.
    Accessed 2026-11-28.
14. [sphinx.ext.napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html).
    Sphinx developers, master documentation.
    Accessed 2026-11-28.
15. [MyST-Parser](https://myst-parser.readthedocs.io/en/latest/).
    Executable Books project, latest documentation.
    Accessed 2026-11-28.
16. [Sphinx on PyPI](https://pypi.org/project/Sphinx/).
    Sphinx developers, version 9.2.0.
    Accessed 2026-11-28.
17. [MkDocs release notes](https://www.mkdocs.org/about/release-notes/).
    MkDocs team, version 1.6.1.
    Accessed 2026-11-28.
18. [Version 2, Discussion 4077](https://github.com/mkdocs/mkdocs/discussions/4077).
    lovelydinosaur (MkDocs maintainer), GitHub Discussions, January 21, 2026.
    Accessed 2026-11-28.
19. [What MkDocs 2.0 means for your documentation projects](https://squidfunk.github.io/mkdocs-material/blog/2026/02/18/mkdocs-2.0/).
    Martin Donath, Alex Voss, and Kathi, Material for MkDocs blog, February 18, 2026.
    Accessed 2026-11-28.
20. [Material for MkDocs](https://github.com/squidfunk/mkdocs-material).
    Martin Donath and contributors, version 9.8.2.
    Accessed 2026-11-28.
21. [Zensical: A modern static site generator built by the Material for MkDocs team](https://squidfunk.github.io/mkdocs-material/blog/2025/11/05/zensical/).
    Martin Donath, Alex Voss, Kathi, and Timothée Mazzucotelli, Material for MkDocs blog, November 5, 2025, updated October 2026.
    Accessed 2026-11-28.
22. [MkDocs compatibility](https://zensical.org/docs/compatibility/mkdocs/).
    Zensical documentation, undated.
    Accessed 2026-11-28.
23. [Introduction, Docusaurus](https://docusaurus.io/docs).
    Meta Open Source, Docusaurus 3.10.2.
    Accessed 2026-11-28.
24. [Jupyter Book](https://jupyterbook.org/).
    Project Jupyter, Jupyter Book 2.
    Accessed 2026-11-28.
25. [Install the MyST Markdown Command Line Interface](https://mystmd.org/guide/installing).
    Jupyter Executable Books, undated.
    Accessed 2026-11-28.
26. [mkdocstrings](https://mkdocstrings.github.io/).
    Timothée Mazzucotelli and contributors, version 1.0.8.
    Accessed 2026-11-28.
27. [Sunsetting the Insiders program](https://pawamoy.github.io/posts/sunsetting-the-sponsorware-strategy/).
    Timothée Mazzucotelli, October 24, 2025.
    Accessed 2026-11-28.
28. [mdx_truly_sane_lists](https://github.com/radude/mdx_truly_sane_lists).
    radude and contributors, undated.
    Accessed 2026-11-28.
29. [Roadmap](https://zensical.org/roadmap/).
    Zensical team, undated.
    Accessed 2026-11-28.
