# ADR 0040: One Configuration File Per Tool

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Each tool reads its configuration from a file of its own, and `pyproject.toml` holds only `[build-system]` and `[project]`, the two tables that build frontends (the tools that build the package) read.
`mutmut` is the one tool without a file named for it: it can read only `pyproject.toml` or `setup.cfg`, so its settings are the only content of `setup.cfg`.
We chose this layout because a contributor looking for a tool's settings should find them in a file named for that tool, and because `pyproject.toml` should describe the package and nothing else.

## Context and Problem Statement

[ADR 0039](0039-toolchain-pixi-hatchling-ruff.md) lists our toolchain, and this record states where each tool's configuration, the settings it reads, lives.

The first answer came from [PEP 518](https://peps.python.org/pep-0518/), which made `pyproject.toml` the home of `[build-system]`.
It opened a `[tool]` table "where any tool related to your Python project, not just build tools," may keep settings "as long as they use a sub-table within `[tool]`."
It also stated "the expectation that the same configuration file will be used for future configuration details."
Many Python tools, including those listed below, followed that expectation and read their settings from a `[tool.*]` table in `pyproject.toml`, and our first configuration kept them there.
[PEP 621](https://peps.python.org/pep-0621/) added the `[project]` table for "a project's core metadata."

Those two tables, `[build-system]` and `[project]`, must stay in `pyproject.toml`, because build frontends read them there.

The other tables can move: most of our tools can also read a file of their own, and each gives that file precedence over `pyproject.toml`:

- Ruff: "the `ruff.toml` file will take precedence over the `pyproject.toml` file," and "Ruff ignores any `pyproject.toml` files that lack a `[tool.ruff]` section" ([Configuring Ruff](https://docs.astral.sh/ruff/configuration/)).
- `ty`: "`ty.toml` files take precedence over `pyproject.toml` files" ([`ty` configuration](https://docs.astral.sh/ty/configuration/)).
- `pytest` 9: `pytest.toml` was "Added in version 9.0," and "`pytest.toml` files take precedence over other files, even when empty" ([pytest configuration](https://docs.pytest.org/en/stable/reference/customize.html)).
- `coverage.py`: when `.coveragerc` is absent it looks "in this order: `.coveragerc.toml`, `setup.cfg`, `tox.ini`, or `pyproject.toml`," and it uses "The first file found" that holds its settings ([`coverage.py` configuration](https://coverage.readthedocs.io/en/latest/config.html)).
  Support for `.coveragerc.toml` arrived in 7.13.0 ([`coverage.py` changes](https://coverage.readthedocs.io/en/latest/changes.html)).
- Hatch: settings can be defined in either `pyproject.toml` or `hatch.toml`, and "Top level keys in the latter file take precedence when defined in both" ([Hatch introduction](https://hatch.pypa.io/latest/intro/)).
- `pixi`: it reads `pixi.toml`, or `[tool.pixi]` tables in `pyproject.toml`, and when both exist "the manifest with the highest priority will be used," which is `pixi.toml` ([pixi manifest reference](https://pixi.prefix.dev/latest/reference/pixi_manifest/)).

`mutmut` is the exception.
According to its documentation and the configuration reader on its main branch, `mutmut` reads its settings only from `[tool.mutmut]` in `pyproject.toml` or `[mutmut]` in `setup.cfg` ([mutmut documentation](https://mutmut.readthedocs.io/en/latest/); [mutmut configuration source](https://raw.githubusercontent.com/boxed/mutmut/main/src/mutmut/configuration.py)).
It runs the tests in `mutants/`, its working copy of the tree.
By default it copies `tests/`, some lockfiles, and only two configuration files there, `setup.cfg` and `pyproject.toml`, and any other file must be listed in `also_copy` ([mutmut configuration source](https://raw.githubusercontent.com/boxed/mutmut/main/src/mutmut/configuration.py)).

## Decision Drivers

- A tool's settings are found in a file named for that tool.
- `pyproject.toml` describes the package and nothing else.
- Moving the settings changes no value and no behavior.
- Every tool still reads exactly the settings it read before, including inside the copy of the tree that `mutmut` makes.
- The source distribution (sdist) carries the same configuration as the repository.
- The rule is simple enough to apply to every tool added later.

## Prior Art and Market

The packaging standard points toward one file: [PEP 518](https://peps.python.org/pep-0518/) reserved `[tool.$NAME]` for "a project" that owns "the entry for `$NAME`" on PyPI, with the expectation quoted above.
The Scientific Python Development Guide tells projects to "use `pyproject.toml` or the pytest TOML ones" for pytest settings ([Scientific Python: pytest](https://learn.scientific-python.org/development/guides/pytest/)), so both conventions are accepted there.

The tools, for their part, support a file of their own and rank it above `pyproject.toml`, with `mutmut` the exception shown in the last row:

| Tool | Own file | Table in `pyproject.toml` | Which wins |
| --- | --- | --- | --- |
| Ruff | `ruff.toml` or `.ruff.toml` | `[tool.ruff]` | own file ([Ruff](https://docs.astral.sh/ruff/configuration/)) |
| `ty` | `ty.toml` | `[tool.ty]` | own file ([`ty`](https://docs.astral.sh/ty/configuration/)) |
| pytest 9 | `pytest.toml` with `[pytest]` | `[tool.pytest]` | own file ([pytest](https://docs.pytest.org/en/stable/reference/customize.html)) |
| `coverage.py` | `.coveragerc` or `.coveragerc.toml` | `[tool.coverage]` | own file ([`coverage.py`](https://coverage.readthedocs.io/en/latest/config.html)) |
| Hatch | `hatch.toml` | `[tool.hatch]` | own file, key by key ([Hatch](https://hatch.pypa.io/latest/intro/)) |
| pixi | `pixi.toml` | `[tool.pixi]` | own file ([pixi](https://pixi.prefix.dev/latest/reference/pixi_manifest/)) |
| `mutmut` (main branch) | none; `setup.cfg` `[mutmut]` | `[tool.mutmut]` | `pyproject.toml` first ([mutmut source](https://raw.githubusercontent.com/boxed/mutmut/main/src/mutmut/configuration.py)) |

`pytest` never merges candidates: "Options from multiple `configfiles` candidates are never merged" ([pytest configuration](https://docs.pytest.org/en/stable/reference/customize.html)), and `coverage.py` likewise stops at "The first file found" ([`coverage.py` configuration](https://coverage.readthedocs.io/en/latest/config.html)).
For pytest and `coverage.py`, a project that keeps settings in two places gets the settings of one place only.

The trade-off is between one file that holds everything and a root directory with more files.
One file is one place to look, as PEP 518 expected.
Many files make each tool's settings self-contained and keep `pyproject.toml` small enough to read as package metadata.
We want `pyproject.toml` to read as package metadata alone, so for provsnap the self-contained files matter more.

## Considered Options

1. A separate configuration file for each tool, with `setup.cfg` for `mutmut` alone (chosen).
2. All tool configuration in `pyproject.toml`.
3. A separate file for each tool, with the settings of `mutmut` in `pyproject.toml`.

## Decision Outcome

We chose option 1.
It is the only option in which `pyproject.toml` holds only what build frontends read, every tool's settings sit in a file named for it, and `mutmut` still finds its settings without a tool table in `pyproject.toml`.

### Rules

- `pyproject.toml` holds only `[build-system]` and `[project]`.
- Each tool reads its configuration from a file of its own:
    - `hatch.toml` configures `hatchling` and `hatch-vcs`.
    - `pixi.toml` configures `pixi`.
    - `ruff.toml` configures Ruff.
    - `ty.toml` configures `ty`, with the target Python version under `[environment]`.
    - `pytest.toml` configures `pytest`, in the native `[pytest]` table of pytest 9.
    - `.coveragerc.toml` configures `coverage`.
    - `setup.cfg` configures `mutmut`, and it holds nothing else.
- `pytest.toml` is listed in the `also_copy` setting of `mutmut`, so the copy in `mutants/` runs pytest with the same settings.
  The same setting also lists `docs/spec/`.
- The sdist includes each of these files, so it carries the same configuration as the repository.
  `hatch.toml` lists the others in its sdist `include` setting, and `hatchling` always includes `pyproject.toml` and `hatch.toml` themselves ([Hatch sdist builder](https://hatch.pypa.io/latest/plugins/builder/sdist/)).
- A tool added later follows the same rule, as the docs build does with `zensical.toml` ([ADR 0048](0048-docs-toolchain.md)).

### Consequences

- Good: every tool except `mutmut` reads its settings from a file named for it, and `pyproject.toml` holds only what build frontends read.
- Good: the move from `pyproject.toml` changed no value.
  `pixi.lock` still satisfied the manifest and stayed byte for byte unchanged, and the wheel did not change.
- Good: Ruff, `ty`, pytest, and pixi would ignore a stray `[tool.*]` table added later, not merge it with our settings, because each tool's own file wins over `pyproject.toml`.
- Bad: the repository root holds more files, and a contributor looking for a tool's settings opens that tool's file, not `pyproject.toml`.
- Bad: `setup.cfg` is a legacy name that suggests setuptools, though provsnap does not use setuptools to build.
- Risk: a stray `[tool.hatch]` table in `pyproject.toml` would be merged with `hatch.toml` for any top-level key that `hatch.toml` does not define, because Hatch gives `hatch.toml` precedence only for "Top level keys" defined in both ([Hatch introduction](https://hatch.pypa.io/latest/intro/)).
  Review checks for it, since `pyproject.toml` may hold only two tables.
- Risk: a stray `[tool.mutmut]` table in `pyproject.toml` would take precedence over `setup.cfg`, because `mutmut` checks `pyproject.toml` first ([mutmut configuration source](https://raw.githubusercontent.com/boxed/mutmut/main/src/mutmut/configuration.py)).
  Review checks for this in the same way.

### Confirmation

- Review checks that `pyproject.toml` holds only `[build-system]` and `[project]`, and that a new tool's settings arrive in a file of their own.
- The `build` and `smoke-install` tasks build the sdist and install it, so a source distribution that lacks a file its build needs fails the gate.
- The `mutation` task runs pytest inside `mutants/` with the settings copied there.
- No automated test yet fails on a `[tool.*]` table in `pyproject.toml`; a short unit test that parses the file and checks its top-level keys would add one.

## Pros and Cons of the Options

### A Separate File for Each Tool (Chosen)

Each tool reads a file of its own; `mutmut`, which has no file named for it, reads `setup.cfg`.

- Good, because each tool's settings are self-contained and found by the tool's name.
- Good, because `pyproject.toml` stays a short statement of the package.
- Good, because for Ruff, `ty`, pytest, `coverage.py`, and pixi the tool's own file replaces any table in `pyproject.toml`.
- Bad, because eight configuration files for the build, test, lint, and docs tools sit beside `pyproject.toml` in the root, counting `zensical.toml`.
  `REUSE.toml`, `.pre-commit-config.yaml`, and `.harper-dictionary.txt` add three more.
- Neutral, because `mutmut` needs `setup.cfg`, a file with another tool's history.

### All Tool Configuration in the `pyproject.toml` File

Keep every `[tool.*]` table in `pyproject.toml`, as PEP 518 expected.

- Good, because one file is one place to look, as PEP 518 expected ([PEP 518](https://peps.python.org/pep-0518/)).
- Good, because `mutmut` and pytest copy and read it without extra settings.
- Bad, because `pyproject.toml` grows from package metadata into the configuration of every tool, which makes the package's declared metadata harder to review.
- Bad, because a tool's own file, if one were ever added, would silently win over its table.

### The Settings of `mutmut` in the `pyproject.toml` File

Use a file per tool, except for `[tool.mutmut]`, which stays in `pyproject.toml`.

- Good, because `setup.cfg` would not be needed at all.
- Bad, because that would put a tool table back into `pyproject.toml`.

## Open Questions and Further Research

- `mutmut` 3.9.0 was released on 2026-11-28 ([mutmut on PyPI](https://pypi.org/project/mutmut/)), and its changelog adds new settings such as `mutants_dir` ([mutmut history](https://github.com/boxed/mutmut/blob/main/HISTORY.rst)).
  We do not know whether a later release will read a file of its own, which would let `setup.cfg` go.
  We would check each `mutmut` upgrade's configuration reader (research priority: low).
- We have not checked whether every editor integration our contributors use (Ruff, `ty`, and pytest plugins for common editors) finds the separate files without extra settings.
  A short check in the two or three most common editors would answer it (research priority: low).
- We have no automated check that the sdist carries every configuration file.
  Comparing the files in the built sdist with the tracked configuration files in the `build` task would add one (research priority: medium).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the toolchain whose configuration this record places.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the settings in `ty.toml`.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): the settings in `.coveragerc.toml` and `setup.cfg`.
- [ADR 0048](0048-docs-toolchain.md): the docs build, configured in `zensical.toml`.

## References

1. [PEP 518: Specifying Minimum Build System Requirements for Python Projects](https://peps.python.org/pep-0518/).
   Brett Cannon, Nathaniel J.
   Smith, Donald Stufft, 2016, Final.
   Accessed 2026-11-28.
2. [PEP 621: Storing project metadata in pyproject.toml](https://peps.python.org/pep-0621/).
   Brett Cannon and others, Final.
   Accessed 2026-11-28.
3. [Configuring Ruff](https://docs.astral.sh/ruff/configuration/).
   Astral, latest documentation.
   Accessed 2026-11-28.
4. [Configuration | ty](https://docs.astral.sh/ty/configuration/).
   Astral, latest documentation.
   Accessed 2026-11-28.
5. [Configuration | pytest documentation](https://docs.pytest.org/en/stable/reference/customize.html).
   pytest-dev, stable documentation.
   Accessed 2026-11-28.
6. [Configuration reference | Coverage.py](https://coverage.readthedocs.io/en/latest/config.html).
   Ned Batchelder, latest documentation.
   Accessed 2026-11-28.
7. [Change history for coverage.py](https://coverage.readthedocs.io/en/latest/changes.html).
   Ned Batchelder, through 7.17.5 (2026-11-23).
   Accessed 2026-11-28.
8. [Introduction - Hatch](https://hatch.pypa.io/latest/intro/).
   PyPA, latest documentation.
   Accessed 2026-11-28.
9. [Pixi Manifest](https://pixi.prefix.dev/latest/reference/pixi_manifest/).
   prefix.dev, latest documentation.
   Accessed 2026-11-28.
10. [mutmut documentation](https://mutmut.readthedocs.io/en/latest/).
    Anders Hovmöller, latest documentation.
    Accessed 2026-11-28.
11. [mutmut source: configuration.py](https://raw.githubusercontent.com/boxed/mutmut/main/src/mutmut/configuration.py).
    Anders Hovmöller, main branch.
    Accessed 2026-11-28.
12. [Testing with pytest | Scientific Python Development Guide](https://learn.scientific-python.org/development/guides/pytest/).
    Scientific Python.
    Accessed 2026-11-28.
13. [Hatch: the sdist builder](https://hatch.pypa.io/latest/plugins/builder/sdist/).
    PyPA, latest documentation.
    Accessed 2026-11-28.
14. [mutmut on PyPI](https://pypi.org/project/mutmut/).
    Anders Hovmöller, version 3.9.0 (2026-11-28).
    Accessed 2026-11-28.
15. [mutmut HISTORY.rst](https://github.com/boxed/mutmut/blob/main/HISTORY.rst).
    Anders Hovmöller, main branch.
    Accessed 2026-11-28.
