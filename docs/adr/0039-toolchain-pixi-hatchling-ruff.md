# ADR 0039: The Toolchain of `pixi`, `hatchling` and `hatch-vcs`, and Ruff `ALL`

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We manage every environment and every check with one `pixi` workspace, which draws its packages from conda-forge and records them in a committed `pixi.lock`.
For the build, we make the wheel and source distribution (sdist) with `hatchling`, and `hatch-vcs` derives the version from git.
For linting and formatting, we use Ruff, with `select = ["ALL"]` and a short ignore list in which each entry has a stated reason.
Within the workspace, tools whose upgrades must be deliberate are pinned exactly in `pixi.toml`, and a `py312-min` environment tests every runtime dependency at its declared floor.
The main reason is that provsnap's claim rests on a reproducible build of its own: every developer and every check must use the same Python, the same dependencies, and the same versions of the tools that judge the code.

## Context and Problem Statement

Provsnap writes hash-pinned lockfiles for datasets, so a user must be able to trust that the software that wrote a lock was itself built and checked in a known way.
That trust requires every developer and every check to use the same Python, the same runtime dependencies, and the same versions of the tools that judge the code.

Some of those tools change their verdicts from release to release.
Ruff's documentation says of its `ALL` selector: "Enabling `ALL` will implicitly enable new rules whenever you upgrade" ([Ruff linter documentation](https://docs.astral.sh/ruff/linter/)).
Ruff's versioning policy lists "A rule is promoted to stable" among the changes a minor release may make ([Ruff versioning](https://docs.astral.sh/ruff/versioning/)).
The README of `ty`, Astral's type checker, says that "breaking changes, including changes to diagnostics, may occur between any two versions" ([`ty` README](https://github.com/astral-sh/ty)).
A version pinned only in a lockfile gives no protection from those changes, because it moves whenever the lock is updated.
That is what `pixi update` does: its reference describes it as "Update dependencies to newer compatible versions" ([pixi update reference](https://pixi.prefix.dev/latest/reference/cli/pixi/update/)), and our dependency updates run it ([ADR 0056](0056-dependency-updates.md)).

The lint configuration raises a second problem: a rule turned off without a stated reason cannot be reviewed.

A third problem lies outside the workspace: users who install provsnap with `pip` get whatever versions satisfy the declared ranges, down to their floors, not the versions the developers tested.

A fourth problem concerns the tools our users already work with: provsnap's users work in bioinformatics and cheminformatics, where many tools ship as `conda` packages.
Bioconda describes itself as "Providing over 12,000 bioinformatics packages for the Conda and Pixi package managers" and notes that it "heavily depends on the conda-forge channel" ([Bioconda](https://bioconda.github.io/)).
Our design plans for the similarity tests to bring Bioconda tools such as MMseqs2 ([Bioconda: `mmseqs2`](https://bioconda.github.io/recipes/mmseqs2/README.html)) into the same lockfile.

## Decision Drivers

- One command reproduces any environment and any check from a committed lock.
- Upgrading a tool that judges the code is a deliberate change of its own.
- The same lockfile can hold conda-forge and Bioconda packages as well as Python packages.
- The declared dependency floors are tested, not only declared.
- The build uses a standard backend that any frontend following Python Enhancement Proposal (PEP) 517 can drive.
- One fast tool lints and formats, and every rule it skips has a reason a reviewer can read.
- The number of tools a contributor must install stays small: `pixi` and git.

## Prior Art and Market

Python projects manage their environments with one of several families of tools.

- **`conda` and mamba:** Conda "provides package, dependency, and environment management for any language" ([`conda` documentation](https://docs.conda.io/projects/conda/en/latest/index.html)), and its packages come from channels, which its documentation defines as the locations where `conda` packages are stored ([`conda` channels](https://docs.conda.io/projects/conda/en/stable/user-guide/concepts/channels.html)).
  conda-forge describes itself as "community-driven packaging" for `conda` ([conda-forge documentation](https://conda-forge.org/docs/)).
  Mamba is "a fast, robust, and cross-platform package manager" compatible with `conda` packages ([mamba documentation](https://mamba.readthedocs.io/en/latest/)).
- **`pixi`:** Pixi "defaults to the biggest Conda package repository, conda-forge," and adds "Support for `pyproject.toml` and PyPI" through `uv`, with lockfiles "built-in" ([pixi documentation](https://pixi.prefix.dev/latest/)).
  A pixi workspace defines environments from "features, reusable parts that can be shared between environments," and a solve group makes environments that share a dependency resolve it to "exactly the same dependency versions" ([pixi multi-environment](https://pixi.prefix.dev/latest/workspace/multi_environment/)).
  The lockfile "lists the exact dependencies that were resolved" and is "human readable" ([pixi lock file](https://pixi.prefix.dev/latest/workspace/lock_file/)).
- **`uv`:** `uv` is "A single tool to replace `pip`, `pip-tools`, `pipx`, `poetry`, `pyenv`, `twine`, `virtualenv`, and more," with "a universal lockfile" ([`uv` documentation](https://docs.astral.sh/uv/)).
  It installs from Python package indexes: by default, `uv` "uses the Python Package Index (PyPI)," and it supports "PyPI-style registries that implement the PEP 503 Simple Repository API" and flat indexes ([`uv` indexes](https://docs.astral.sh/uv/concepts/indexes/)).
  Its documentation does not describe `conda` channels as a source.
- **Poetry:** Poetry "is a tool for dependency management and packaging in Python" and "offers a lockfile to ensure repeatable installs" ([Poetry documentation](https://python-poetry.org/docs/)); it installs "the exact versions listed in `poetry.lock`" ([Poetry basic usage](https://python-poetry.org/docs/basic-usage/)).
- **Hatch:** Hatch offers "Robust environment management with support for custom scripts and UV" and "Test execution with known best practices" ([Hatch documentation](https://hatch.pypa.io/latest/)).

| Tool | Installs from `conda` channels | Installs from Python package indexes | Lockfile named in the cited documentation |
| --- | --- | --- | --- |
| `conda` or mamba | yes | not described | none |
| pixi | yes, conda-forge by default | yes, through `uv` | `pixi.lock` |
| `uv` | not described | yes | `uv.lock` |
| Poetry | not described | yes | `poetry.lock` |
| Hatch | not described | yes | none |

`pip`, the baseline for comparison, installs from "PyPI (and other indexes)," version-control (VCS) URLs, local directories, and archives, through indexes "compliant with PEP 503" ([pip install](https://pip.pypa.io/en/stable/cli/pip_install/)).
Of the tools in the table, only pixi's documentation describes `conda` channels, PyPI packages, and a lockfile together, with tasks and multiple environments in one workspace.
Researchers who already use `conda` or mamba can read a `pixi.toml` as a `conda` environment with a lock and tasks added.

The build step has a standard interface: [PEP 517](https://peps.python.org/pep-0517/) defines `build-backend` as "a string naming a Python object that will be used to perform the build," so any standard frontend can build a project with any compliant backend.
The Python Packaging User Guide uses Hatchling by default and says the same project "will work identically with Setuptools, Flit, PDM, and others that support the [project] table for metadata."
It adds that "Build backends have different levels of functionality" ([Packaging Python Projects](https://packaging.python.org/en/latest/tutorials/packaging-projects/)).
Hatchling describes itself as a "Modern, extensible Python build backend" and is at 1.33.0, released 2026-10-28 ([hatchling on PyPI](https://pypi.org/project/hatchling/)).
A second candidate, pixi's own build backend, must be enabled with a preview flag because "the build feature is still in preview" ([pixi build](https://pixi.prefix.dev/latest/build/getting_started/)).

A build also needs a version, and `setuptools-scm` "extracts Python package versions from `git`, `hg`, or `jj` (Jujutsu) metadata" ([`setuptools-scm` documentation](https://setuptools-scm.readthedocs.io/en/latest/)).
For a commit after the latest tag, its default scheme gives `{next_version}.dev{distance}+{scm letter}{revision hash}` ([`setuptools-scm` usage](https://setuptools-scm.readthedocs.io/en/latest/usage/)).
`hatch-vcs` is "a plugin for Hatch that uses your preferred version control system (like Git) to determine project versions," and it takes a table of `setuptools-scm` parameters.
Its `fallback-version` option sets "The version that will be used if no other method for detecting the version is successful" ([`hatch-vcs` repository](https://github.com/ofek/hatch-vcs)).
Its latest release is 0.5.0, of 2025-05-27, and its classifiers stop at Python 3.13 ([`hatch-vcs` on PyPI](https://pypi.org/project/hatch-vcs/)).

Among the tools that judge the code, Flake8 "is a wrapper around" PyFlakes, pycodestyle, and "Ned Batchelder's McCabe script," and it is extended through plugins ([Flake8 repository](https://github.com/PyCQA/flake8)).
Pylint checks code without running it; its README says "This makes pylint slower, but it also lets pylint find more issues if your code is not fully typed" ([Pylint repository](https://github.com/pylint-dev/pylint)).
For formatting alone, Black is "The uncompromising code formatter" ([Black documentation](https://black.readthedocs.io/en/stable/)).
Ruff is "An extremely fast Python linter and code formatter, written in Rust," with "Over 900 built-in rules," and it "can be used to replace Flake8 (plus dozens of plugins), Black, isort, pydocstyle, pyupgrade, autoflake, and more" ([Ruff documentation](https://docs.astral.sh/ruff/)).
Its formatter is "designed as a drop-in replacement for Black," and on "extensive Black-formatted projects like Django and Zulip, > 99.9% of lines are formatted identically" ([Ruff formatter](https://docs.astral.sh/ruff/formatter/)).

The Python Packaging User Guide also advises on the package layout: the `src` layout "helps prevent accidental usage of the in-development copy of the code."
It adds that the `src` layout "helps enforce that an editable installation is only able to import files that were meant to be importable" ([the guide on `src` and flat layouts](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/)).

## Considered Options

1. `pixi` with conda-forge, `hatchling` with `hatch-vcs`, and Ruff `ALL`, with exact pins in `pixi.toml` and a floor environment (chosen).
2. Environments from PyPI alone, for example with `uv`.
3. The build backend of `pixi`.
4. Pins held only in `pixi.lock`.
5. A curated Ruff rule set, or Ruff's defaults.
6. Testing the floors only before a release.

## Decision Outcome

We chose option 1.
It is the only option that meets every driver.
`pixi` reproduces each environment and check from one lock, and that lock can hold conda-forge and Bioconda packages.
Exact pins in `pixi.toml` make each upgrade of a judging tool a change of its own, and `py312-min` tests the floors at every gate run.
`hatchling` is a standard backend, and Ruff `ALL` gives one fast linter and formatter whose every exception is written down.

### Rules

- **Environments and tasks in `pixi`:** One `pixi` workspace is declared in `pixi.toml`, and `pixi.lock` is committed.
  Packages come from conda-forge, runtime dependencies included, except `mutmut`, which comes from PyPI because the conda-forge build, 3.8.0 ([mutmut on conda-forge](https://api.anaconda.org/package/conda-forge/mutmut)), crashes with pytest 9.2, which 3.8.1 fixed ([mutmut history](https://github.com/boxed/mutmut/blob/main/HISTORY.rst)).
  Provsnap itself is installed in editable mode.
  Each supported Python version has one test environment in its own solve group, and linting, docs, mutation testing, the `croissant` extra, auditing, and building each have a separate environment ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)).
  Every check is a `pixi` task.
  The workspace sets `requires-pixi = ">=0.85.0"`.
- **Exact pins for deliberate upgrades:** Tools whose upgrades must be deliberate are pinned with `==` in `pixi.toml`, not only in `pixi.lock`.
  The pinned tools are `ruff`, `ty`, `pytest`, `coverage`, `pytest-cov`, `pytest-benchmark`, `zensical`, `mkdocstrings`, `mkdocstrings-python`, `markdown-it-py`, `mutmut`, `pip-audit`, `zizmor`, and `reuse`.
  Hypothesis, which released 20 versions between 2026-10-19 and 2026-11-28 ([hypothesis on PyPI](https://pypi.org/project/hypothesis/#history)), is pinned only in the lock.
- **A lowest-dependency environment:** `py312-min` installs every runtime dependency at its declared floor on Python 3.12 and runs the full test suite.
  A unit test, `tests/unit/test_dependency_pins.py`, checks that each floor pin equals the floor declared in `[project].dependencies`, and that the conda-forge and PyPI copies of each range agree.
- **Build with `hatchling` and `hatch-vcs`:** A standard build backend builds the wheel and sdist, and `hatch-vcs` derives the version from git.
  The backend and its version plugins are pinned exactly in `[build-system]`: `hatchling==1.33.0`, `hatch-vcs==0.5.0`, `setuptools-scm==10.3.4`, and `vcs-versioning==2.6.0`.
  The repository has no git tags before the first release ([ADR 0054](0054-no-tags-before-0-1.md)), so builds carry development versions such as `0.1.devN+g<sha>`, and a build without git metadata falls back to `0.0`.
- **Lint and format with Ruff and `select = ["ALL"]`:** The Ruff formatter is the only formatter.
  The ignore list is short, and this record holds the reason for each entry, because the configuration files carry few comments:
    - `COM812` conflicts with the Ruff formatter, which owns trailing commas.
    - `D203` and `D213` conflict with `D211` and `D212`, the Google-style choices ([ADR 0043](0043-google-style-docstrings.md)).
    - `TID251`, the banned-API rule, applies only to the pure core ([ADR 0008](0008-pure-core-behind-six-ports.md)).
    - In tests, `INP001` is off because pytest imports test modules in importlib mode, without packages; `S101` is off because pytest reports failures through `assert`; and `PLR2004` is off because expected values read more clearly as literals.
    - In the independent oracle under `tests/oracle/lockv1/`, `RET503` is off because a function may end in a call that never returns, which Ruff cannot see.
      `C901`, `PLR0911`, and `PLR0912` are off there as well.
    - In `tests/oracle/test_vectors.py`, `ANN401` is off because the vectors are untyped JSON read from a file, so their accessors return `Any`.
- **Copyright header:** `ALL` turns on `CPY001`, and we keep it on: its `notice-rgx` setting enforces the SPDX (Software Package Data Exchange) header that every Python file carries ([ADR 0047](0047-reuse-and-spdx-headers.md)).
- **Layout:** the package uses a `src` layout.
- **One configuration file per tool:** `pyproject.toml` holds only the build system and the package metadata ([ADR 0040](0040-one-configuration-file-per-tool.md)).

### Consequences

- Good: `pixi install` and `pixi run <task>` reproduce any environment and any check from the lock.
- Good: upgrading Ruff or `ty` is a deliberate, reviewed change of its own, never a side effect of `pixi update`.
- Good: the floors are tested, not just declared.
  That matters because some outputs differ across versions: in our probe of 2026-11-27, Parquet bytes differed between `pyarrow` 18.1.0 and 26.0.1, and gzip output differed between Python 3.12 and 3.15 for the same input and settings.
  Neither is hashed, by design, and the floor environment, with the `golden-ids` task, is what shows that no hashed output they check depends on such versions.
  The `golden-ids` task compares the snapshot IDs of fixed fixtures across every test environment and fails on any difference ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)).
- Good: the same lock can later hold conda-forge and Bioconda tools, such as MMseqs2, beside the Python packages.
- Bad: each Ruff upgrade may bring new rules that fail on existing code.
  The exact pin turns that into a planned change.
- Bad: contributors need `pixi` 0.85.0 or later, as well as git.
- Risk: `hatch-vcs` has had no release since May 2025 ([`hatch-vcs` on PyPI](https://pypi.org/project/hatch-vcs/)).
  It is a thin plugin over `setuptools-scm`, which is maintained, and the exact pins keep it stable.
  We would notice a break as a failed `build` or `smoke-install` task.
- Risk: an editable install records the version current when it was installed, so no test compares the installed version with a git tag, and release artifacts are always built fresh.
  The `smoke-install` task fails if an installed wheel or sdist reports the no-git fallback `0.0`.

### Confirmation

- `pixi run check` runs every check in a fixed order: `fmt-check`, `lint`, `typecheck`, `reuse`, `grammar`, `test-all`, `golden-ids`, `cov`, `doctest`, `zizmor`, `docs`, `audit`, `build`, and `smoke-install` ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
- `fmt-check` and `lint` run `ruff format --check` and `ruff check`.
- `tests/unit/test_dependency_pins.py` keeps the three copies of each floor in agreement.
- `build` builds a fresh sdist and a wheel from it, and `smoke-install` installs both into clean Python 3.12 and 3.15 virtual environments and imports them.
- Review checks that a change to an exact pin in `pixi.toml` arrives on its own, and that a new Ruff ignore comes with its reason in this record.

## Pros and Cons of the Options

### A Toolchain of `pixi`, `hatchling` with `hatch-vcs`, and Ruff `ALL` (Chosen)

One `pixi` workspace with conda-forge packages and exact tool pins, a standard backend with a git-derived version, and Ruff with every rule on.

- Good, because one lock and one task runner cover every environment and every check.
- Good, because conda-forge and Bioconda packages can join the same lock.
- Good, because exact pins make tool upgrades deliberate.
- Good, because Ruff replaces Flake8, its plugins, isort, pydocstyle, and Black with one fast tool ([Ruff documentation](https://docs.astral.sh/ruff/)).
- Bad, because `pixi` is less familiar to Python developers than `pip` or `uv`, and contributors must install it.
- Bad, because `ALL` makes each Ruff upgrade a review of the rules it newly enables.
- Neutral, because `mutmut` still comes from PyPI, through pixi's PyPI support.

### Environments from PyPI Alone

Manage the environments with `uv` or Poetry and PyPI packages only.

- Good, because `uv` and Poetry are widely known, the `uv` documentation calls it "10-100x faster" than `pip`, and `uv` has a universal lockfile ([`uv` documentation](https://docs.astral.sh/uv/)).
- Good, because `uv` can already test lower bounds with `--resolution lowest` ([`uv` resolution](https://docs.astral.sh/uv/concepts/resolution/)).
- Bad, because neither `pip` nor `uv` lists `conda` channels among the sources it installs from ([pip install](https://pip.pypa.io/en/stable/cli/pip_install/); [`uv` indexes](https://docs.astral.sh/uv/concepts/indexes/)).
  The design plans for the same lockfile to bring tools such as MMseqs2 from conda-forge and Bioconda once the similarity tests arrive.

### The `pixi` Build Backend

Build with `pixi build`, which could also produce a `conda` package from the same `pixi.toml`.

- Good, because one `pixi.toml` would drive both the environments and the package.
- Bad, because it is still a preview feature ([pixi build](https://pixi.prefix.dev/latest/build/getting_started/)), so a standard backend builds the wheel and sdist.
- Neutral, because a `conda` package can still be added later, alongside the wheel.

### Pins Held in `pixi.lock` Only

Declare ranges in `pixi.toml` and let the lock hold the exact versions.

- Good, because `pixi.toml` stays shorter and updates need no edits to it.
- Bad, because every `pixi update` would move those versions, so a tool upgrade would no longer be a change of its own.

### A Curated Ruff Rule Set, or Ruff's Defaults

Select a list of rule families, or use Ruff's default set.

- Good, because upgrades would turn on no new rules.
- Bad, because the code would be checked against fewer rules, and a rule left out would be left out silently, with no recorded reason.
- Neutral, because Ruff's documentation advises using `ALL` "with discretion" ([Ruff linter documentation](https://docs.astral.sh/ruff/linter/)); the exact pin is how we exercise that discretion.

### Testing the Floors Only Before a Release

Run the floor environment only as part of release preparation.

- Good, because it is cheaper: one environment fewer at every gate run.
- Bad, because a broken floor would be found late.

## Open Questions and Further Research

- The `hatch-vcs` plugin has had no release since 2025-05-27, and its classifiers stop at Python 3.13 ([`hatch-vcs` on PyPI](https://pypi.org/project/hatch-vcs/)).
  We do not know whether it will keep working with future `setuptools-scm` and `vcs-versioning` releases.
  We would find out by watching each pinned upgrade of `setuptools-scm` in the `build` task, and by evaluating the version-source alternatives for `hatchling` before 0.1 (research priority: medium).
- We have not measured how much `pixi` raises the cost of a first contribution compared with `uv`.
  That cost matters because external contributors and reviewers from companies may expect a PyPI-only workflow.
  A short trial with a few outside contributors, timing a first `pixi run check`, would answer the question (research priority: low).
- A `conda` package of provsnap, built from the same `pixi.toml` once `pixi build` leaves preview, may serve `conda` users better than a wheel.
  We would revisit this record once the feature is stable and conda-forge's own recipe process is compared with it (research priority: low).
- We do not yet know which conda-forge and Bioconda tools the similarity tests will need, or whether they solve for all three platforms in one lock.
  A trial solve with MMseqs2 added would show both (research priority: medium).

## Related Decisions

- [ADR 0040](0040-one-configuration-file-per-tool.md): where each tool in this toolchain reads its configuration.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): how the `pixi` environments are grouped, and how the floors are set.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): `ty`, the type checker pinned here.
- [ADR 0043](0043-google-style-docstrings.md): the docstring convention behind the `D211` and `D212` choices.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): coverage and `mutmut`, run as tasks of this toolchain.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core that `TID251` guards.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): `pixi run check` as the gate.
- [ADR 0047](0047-reuse-and-spdx-headers.md): the SPDX header that `CPY001` enforces.
- [ADR 0054](0054-no-tags-before-0-1.md): why builds carry development versions.
- [ADR 0056](0056-dependency-updates.md): the scheduled `pixi update` that lock-only pins would follow.

## References

1. [The Ruff Linter](https://docs.astral.sh/ruff/linter/).
   Astral, latest documentation.
   Accessed 2026-11-28.
2. [Versioning | Ruff](https://docs.astral.sh/ruff/versioning/).
   Astral, latest documentation.
   Accessed 2026-11-28.
3. [ty README](https://github.com/astral-sh/ty).
   Astral, repository.
   Accessed 2026-11-28.
4. [pixi update](https://pixi.prefix.dev/latest/reference/cli/pixi/update/).
   prefix.dev, latest documentation.
   Accessed 2026-11-28.
5. [Bioconda](https://bioconda.github.io/).
   Bioconda project.
   Accessed 2026-11-28.
6. [mmseqs2 (Bioconda recipe)](https://bioconda.github.io/recipes/mmseqs2/README.html).
   Bioconda project, version 20.ae60e-0.
   Accessed 2026-11-28.
7. [Conda documentation](https://docs.conda.io/projects/conda/en/latest/index.html).
   conda project.
   Accessed 2026-11-28.
8. [Conda channels](https://docs.conda.io/projects/conda/en/stable/user-guide/concepts/channels.html).
   conda project.
   Accessed 2026-11-28.
9. [conda-forge documentation](https://conda-forge.org/docs/).
   conda-forge community.
   Accessed 2026-11-28.
10. [Mamba documentation](https://mamba.readthedocs.io/en/latest/).
    mamba-org.
    Accessed 2026-11-28.
11. [Pixi](https://pixi.prefix.dev/latest/).
    prefix.dev, latest documentation.
    Accessed 2026-11-28.
12. [Multi Environment - Pixi](https://pixi.prefix.dev/latest/workspace/multi_environment/).
    prefix.dev, latest documentation.
    Accessed 2026-11-28.
13. [Lock File - Pixi](https://pixi.prefix.dev/latest/workspace/lock_file/).
    prefix.dev, latest documentation.
    Accessed 2026-11-28.
14. [uv](https://docs.astral.sh/uv/).
    Astral, latest documentation.
    Accessed 2026-11-28.
15. [Package indexes | uv](https://docs.astral.sh/uv/concepts/indexes/).
    Astral, latest documentation.
    Accessed 2026-11-28.
16. [Poetry: Introduction](https://python-poetry.org/docs/).
    Poetry project, version 2.5.
    Accessed 2026-11-28.
17. [Poetry: Basic usage](https://python-poetry.org/docs/basic-usage/).
    Poetry project, version 2.5.
    Accessed 2026-11-28.
18. [Hatch](https://hatch.pypa.io/latest/).
    PyPA, page dated 2025-10-17.
    Accessed 2026-11-28.
19. [PEP 517: A build-system independent format for source trees](https://peps.python.org/pep-0517/).
    Nathaniel J.
    Smith, Thomas Kluyver, 2015, Final.
    Accessed 2026-11-28.
20. [Packaging Python Projects](https://packaging.python.org/en/latest/tutorials/packaging-projects/).
    Python Packaging Authority.
    Accessed 2026-11-28.
21. [hatchling on PyPI](https://pypi.org/project/hatchling/).
    PyPA, version 1.33.0 (2026-10-28).
    Accessed 2026-11-28.
22. [Getting Started - Pixi (pixi build)](https://pixi.prefix.dev/latest/build/getting_started/).
    prefix.dev, latest documentation.
    Accessed 2026-11-28.
23. [setuptools-scm documentation](https://setuptools-scm.readthedocs.io/en/latest/).
    setuptools-scm project.
    Accessed 2026-11-28.
24. [setuptools-scm usage](https://setuptools-scm.readthedocs.io/en/latest/usage/).
    setuptools-scm project.
    Accessed 2026-11-28.
25. [hatch-vcs repository](https://github.com/ofek/hatch-vcs).
    Ofek Lev.
    Accessed 2026-11-28.
26. [hatch-vcs on PyPI](https://pypi.org/project/hatch-vcs/).
    Ofek Lev, version 0.5.0 (2025-05-27).
    Accessed 2026-11-28.
27. [Flake8 repository](https://github.com/PyCQA/flake8).
    PyCQA.
    Accessed 2026-11-28.
28. [Pylint repository](https://github.com/pylint-dev/pylint).
    pylint-dev.
    Accessed 2026-11-28.
29. [Black documentation](https://black.readthedocs.io/en/stable/).
    Black project, version 26.10.1.
    Accessed 2026-11-28.
30. [Ruff](https://docs.astral.sh/ruff/).
    Astral, latest documentation.
    Accessed 2026-11-28.
31. [The Ruff Formatter](https://docs.astral.sh/ruff/formatter/).
    Astral, latest documentation.
    Accessed 2026-11-28.
32. [src layout vs flat layout](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/).
    Python Packaging Authority.
    Accessed 2026-11-28.
33. [Resolution | uv](https://docs.astral.sh/uv/concepts/resolution/).
    Astral, latest documentation.
    Accessed 2026-11-28.
34. [pip install](https://pip.pypa.io/en/stable/cli/pip_install/).
    Python Packaging Authority, stable documentation.
    Accessed 2026-11-28.
35. [hypothesis on PyPI (release history)](https://pypi.org/project/hypothesis/#history).
    Hypothesis project, version 6.170.23 (2026-11-28).
    Accessed 2026-11-28.
36. [mutmut on conda-forge (anaconda.org API)](https://api.anaconda.org/package/conda-forge/mutmut).
    Anaconda, Inc., latest version 3.8.0.
    Accessed 2026-11-28.
37. [mutmut HISTORY.rst](https://github.com/boxed/mutmut/blob/main/HISTORY.rst).
    Anders Hovmöller, main branch.
    Accessed 2026-11-28.
