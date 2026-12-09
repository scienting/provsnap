# ADR 0043: Google-Style Docstrings, in Markdown

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Every public module, class, function, and method has a docstring in Google style, enforced by Ruff's pydocstyle rules with `convention = "google"`.
The docstrings are written in Markdown, with single backticks for inline code, and `mkdocstrings` renders them with its Google parser; their examples run as doctests.
We chose Google style because it is compact and reads well in the source itself, which suits a codebase meant to be reviewed line by line.

## Context and Problem Statement

Provsnap has a stated public surface ([ADR 0011](0011-public-api-shape.md)), and its API reference is generated from docstrings.
[PEP 257](https://peps.python.org/pep-0257/) sets the baseline: "All modules should normally have docstrings, and all functions and classes exported by a module should also have docstrings," and "Public methods (including the `__init__` constructor) should also have docstrings."
PEP 257 leaves the style open.
It says "The PEP contains conventions, not laws or syntax," and it does not touch "any markup syntax within docstrings," so a project must still choose how sections such as arguments and return values are written.

`mkdocstrings` reads three structured docstring styles, Google, NumPy, and Sphinx: its Python handler offers "common support for Google-style, Numpydoc-style, and Sphinx-style docstrings" ([mkdocstrings-python on PyPI](https://pypi.org/project/mkdocstrings-python/)).
Ruff's pydocstyle rules can enforce the first two: its `convention` setting chooses "Google-style, NumPy-style conventions, or the PEP 257 defaults" ([Ruff settings](https://docs.astral.sh/ruff/settings/)).

`mkdocstrings` reads docstrings as Markdown, while reStructuredText, the markup of Sphinx and numpydoc, writes inline code in double backticks.
Griffe, the library `mkdocstrings` uses to read docstrings, makes "No assumption" about markup and leaves the rendering to the tool that uses it ([Griffe: docstrings](https://mkdocstrings.github.io/griffe/reference/docstrings/)).

## Decision Drivers

- Docstrings read well in the source, where every line is reviewed.
- A linter enforces the style, so a missing or malformed docstring fails the gate.
- The docs build renders the style with no extra plugins.
- One markup language for docstrings and for every other Markdown file.
- Examples in docstrings are tested.
- The style is widely known, so outside contributors can follow it.

## Prior Art and Market

| Style | Sections written as | Markup | Source or users | Ruff `convention` | `mkdocstrings` parser |
| --- | --- | --- | --- | --- | --- |
| Google | `Args:`, `Returns:`, `Raises:`, `Yields:` with indented entries | none prescribed | the [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html) | `google` | `google` |
| NumPy (numpydoc) | `Parameters`, `Returns`, `Raises`, `Examples`, underlined with hyphens | reStructuredText | "NumPy, SciPy, and the scikits" ([numpydoc](https://numpydoc.readthedocs.io/en/latest/format.html)) | `numpy` | `numpy` |
| Sphinx field lists | `:param:`, `:type:`, `:raises:`, `:returns:`, `:rtype:` | reStructuredText | Sphinx projects ([Sphinx Python domain](https://www.sphinx-doc.org/en/master/usage/domains/python.html)) | No dedicated option; the options are `google`, `numpy`, and `pep257` ([Ruff settings](https://docs.astral.sh/ruff/settings/)) | `sphinx` |
| PEP 257 only | a summary line, a blank line, and prose | none | the baseline for all ([PEP 257](https://peps.python.org/pep-0257/)) | `pep257` | none |

The [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html) makes a docstring "mandatory for every function that has one or more of the following properties" it lists.
It asks writers to "List each parameter by name" under `Args:` and to "List all exceptions that are relevant to the interface" under `Raises:`.
Under `Returns:`, writers should "Describe the semantics of the return value, including any type information that the type annotation does not provide."

The second row of the table, the numpydoc standard, is the convention of NumPy, SciPy, and the scikits.
Its documentation says that "NumPy, SciPy, and the scikits follow a common convention for docstrings," that it uses reStructuredText syntax, and that "Each heading should be underlined in hyphens" ([numpydoc format](https://numpydoc.readthedocs.io/en/latest/format.html)).
Researchers who read the NumPy or SciPy reference will know it.

The third row, Sphinx's own field lists, are "reStructuredText field lists" that, inside Python object directives, "are recognized and formatted nicely" ([Sphinx Python domain](https://www.sphinx-doc.org/en/master/usage/domains/python.html)).
Sphinx's Napoleon extension, which reads both Google and NumPy styles, explains the motive for both: "reStructuredText is great, but it creates visually dense, hard to read docstrings" ([Napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html)).
It compares the two: "Google uses indentation to separate sections, whereas NumPy uses underlines," and "NumPy style tends to require more vertical space, whereas Google style tends to use more horizontal space."
It also finds that "Google style tends to be easier to read for short and simple docstrings," and "NumPy style tends be easier to read for long and in-depth docstrings" ([Napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html)).

On the MkDocs side, `mkdocstrings` is "Automatic documentation from sources, for MkDocs" ([mkdocstrings](https://mkdocstrings.github.io/)).
Its Python handler's `docstring_style` option is "The docstring style to expect when parsing docstrings" ([mkdocstrings-python: docstrings options](https://mkdocstrings.github.io/python/usage/configuration/docstrings/)).
Its Google parser, in Griffe, parses sections such as `Parameters`, `Raises`, `Yields`, `Returns`, and `Examples` ([Griffe: docstrings](https://mkdocstrings.github.io/griffe/reference/docstrings/)).
Griffe "is able to visit the Abstract Syntax Tree (AST) of the source code," so the docs build need not import provsnap ([mkdocstrings-python on PyPI](https://pypi.org/project/mkdocstrings-python/)).

The same docstrings can carry tested examples: pytest runs them, and its documentation says "you can also execute doctests directly from docstrings of your classes and functions" ([pytest: doctest](https://docs.pytest.org/en/stable/how-to/doctest.html)).

## Considered Options

1. Google style, in Markdown, enforced by Ruff and rendered by `mkdocstrings`, with doctests (chosen).
2. NumPy style, the convention of NumPy, SciPy, and the scikits.
3. Prose only, with types in the signatures.

## Decision Outcome

We chose option 1.
Google style is compact and reads well in the source, which suits line-by-line review.
Ruff enforces it, `mkdocstrings` renders it, and writing it in Markdown keeps one markup language across the repository.

### Rules

- Every public module, class, function, and method has a docstring in Google style, with `Args`, `Returns`, `Raises`, `Yields`, and `Examples` sections as they apply.
- Ruff's pydocstyle rules enforce the convention, configured with `convention = "google"`.
  Where pydocstyle offers two conflicting rules, the Google-compatible ones apply: `D211` and `D212` are on, and `D203` and `D213` are ignored.
- Docstrings are Markdown.
  Inline code takes single backticks, as in every other Markdown file, and never the double backticks of reStructuredText.
  The same rule holds in comments.
- `mkdocstrings` renders the docstrings with its Google parser ([ADR 0048](0048-docs-toolchain.md)); `zensical.toml`, the configuration file of the Zensical docs build, sets `docstring_style = "google"`.
- The examples in `Examples` sections are doctests, run with `pytest --doctest-modules` on Python 3.12.

### Consequences

- Good: a public name without a docstring, or a docstring whose sections break the style, fails the lint gate.
- Good: every docs build generates each documented name's text from its current docstring.
- Good: the doctest gate runs the examples in docstrings, so an example whose output no longer matches fails the gate.
- Good: one markup language serves docstrings, comments, and every other Markdown file.
- Bad: the list of names in the reference is curated by hand in `docs/api.md`, so a new public name must be added there, and the build does not notice an omission.
- Bad: contributors who know numpydoc from the scientific-Python stack must learn a different section syntax.
- Risk: a reStructuredText habit, such as a double-backtick span or a `::` literal-block marker, would render wrongly; the inline-code guard catches the first.

### Confirmation

- `pixi run lint` runs Ruff with the pydocstyle rules and `convention = "google"`.
- `tests/_guards/inline_code.py`, run by `tests/unit/test_conventions.py`, fails on a double-backtick span that holds no backtick in any tracked Python or Markdown file.
- `pixi run doctest` runs `pytest --doctest-modules src/provsnap` on Python 3.12.
- `pixi run docs` builds the reference with `zensical build --strict --clean`.
- Review checks that a new public name is added to `docs/api.md`.

## Pros and Cons of the Options

### Google Style, in Markdown (Chosen)

Google-style sections, Markdown markup, enforced by Ruff, rendered by `mkdocstrings`.

- Good, because it is compact and reads well in the source.
- Good, because Ruff's `google` convention and `mkdocstrings`' `google` parser support it directly.
- Good, because Napoleon's comparison finds it "easier to read for short and simple docstrings" ([Napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html)).
- Bad, because it is less familiar to scientific-Python readers than numpydoc.

### NumPy Style

The numpydoc standard, with underlined section headings.

- Good, because it is the convention of NumPy, SciPy, and the scikits ([numpydoc format](https://numpydoc.readthedocs.io/en/latest/format.html)), and Ruff and `mkdocstrings` both support it.
- Good, because it suits "long and in-depth docstrings" ([Napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html)).
- Bad, because it "tends to require more vertical space" ([Napoleon](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html)), and the standard is written for reStructuredText, not Markdown.

### Prose Only, with Types in the Signatures

Docstrings as plain prose, with the types left to the annotations.

- Good, because the annotations already carry the types, and prose is the least markup.
- Bad, because a linter cannot check that every argument, return value, and exception is documented, and the reference loses its structured sections.

## Open Questions and Further Research

- Ruff's documentation says that `D203` and `D213` are "disabled when using the `google`, `numpy`, and `pep257` conventions" by default ([Ruff: `D203`](https://docs.astral.sh/ruff/rules/incorrect-blank-line-before-class/); [Ruff: `D213`](https://docs.astral.sh/ruff/rules/multi-line-summary-second-line/)).
  It also says that "Enabling a convention will disable all rules that are not included in the specified convention" ([Ruff settings](https://docs.astral.sh/ruff/settings/)).
  We do not know whether the explicit ignores of `D203` and `D213` still change anything under `select = ["ALL"]`.
  Removing them in a trial and running `ruff check` would show it (research priority: low).
- The reference is curated by hand in `docs/api.md`, and nothing checks it against the public surface.
  A test that compares the names in `docs/api.md` with the package's public names would catch an omission once the public API has more than `__version__` (research priority: medium).
- We have not checked how often scientific users read provsnap's reference in the source rather than on the rendered site.
  The answer bears on how much the in-source readability driver should weigh against numpydoc's familiarity.
  A short question to early users would answer it (research priority: low).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the Ruff configuration that ignores `D203` and `D213`.
- [ADR 0048](0048-docs-toolchain.md): the docs toolchain that renders the docstrings.
- [ADR 0011](0011-public-api-shape.md): the public surface that must be documented.
- [ADR 0045](0045-test-guards.md): the inline-code guard.
- [ADR 0049](0049-one-sentence-per-line.md): the Markdown conventions that docstrings share.

## References

1. [PEP 257: Docstring Conventions](https://peps.python.org/pep-0257/).
   David Goodger, Guido van Rossum, 2001, Active.
   Accessed 2026-11-28.
2. [mkdocstrings-python on PyPI](https://pypi.org/project/mkdocstrings-python/).
   mkdocstrings project, version 2.0.11 (2026-11-12).
   Accessed 2026-11-28.
3. [Settings | Ruff](https://docs.astral.sh/ruff/settings/).
   Astral, latest documentation.
   Accessed 2026-11-28.
4. [Docstrings | Griffe](https://mkdocstrings.github.io/griffe/reference/docstrings/).
   mkdocstrings project.
   Accessed 2026-11-28.
5. [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html).
   Google.
   Accessed 2026-11-28.
6. [Style guide | numpydoc](https://numpydoc.readthedocs.io/en/latest/format.html).
   numpydoc project.
   Accessed 2026-11-28.
7. [The Python Domain | Sphinx](https://www.sphinx-doc.org/en/master/usage/domains/python.html).
   Sphinx project.
   Accessed 2026-11-28.
8. [sphinx.ext.napoleon | Sphinx](https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html).
   Sphinx project.
   Accessed 2026-11-28.
9. [mkdocstrings](https://mkdocstrings.github.io/).
   mkdocstrings project.
   Accessed 2026-11-28.
10. [Docstrings options | mkdocstrings-python](https://mkdocstrings.github.io/python/usage/configuration/docstrings/).
    mkdocstrings project.
    Accessed 2026-11-28.
11. [How to run doctests | pytest](https://docs.pytest.org/en/stable/how-to/doctest.html).
    pytest-dev, stable documentation.
    Accessed 2026-11-28.
12. [incorrect-blank-line-before-class (D203) | Ruff](https://docs.astral.sh/ruff/rules/incorrect-blank-line-before-class/).
    Astral.
    Accessed 2026-11-28.
13. [multi-line-summary-second-line (D213) | Ruff](https://docs.astral.sh/ruff/rules/multi-line-summary-second-line/).
    Astral.
    Accessed 2026-11-28.
