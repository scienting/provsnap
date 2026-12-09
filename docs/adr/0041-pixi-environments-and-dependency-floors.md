# ADR 0041: The `pixi` Environments and Dependency Floors Set by Test

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Each supported Python version and the lowest-dependency environment `py312-min` gets its own solve group; the tool environments that import provsnap share the `py314` solve group; and the tool-only environments stay outside every solve group.
`pixi run check` runs the full suite in all five test environments, and the `golden-ids` task (the golden-ID comparison, our determinism check) checks that all five build the same golden lock from the committed fixtures.
Beyond the grouping, we set each runtime dependency's floor to the oldest version that passes the suite in `py312-min`.
The reason is that users who install with `pip` run combinations the lock does not hold, and only a test at the floors shows that nothing hashed depends on a dependency's version.

## Context and Problem Statement

Each test environment runs the suite against one version of every dependency, the one in `pixi.lock`.
Users who install provsnap with `pip` get no such guarantee: they get whatever versions satisfy the declared ranges, down to their floors.

That matters because some outputs already differ between versions of `pyarrow` and of Python, though none of them is hashed ([ADR 0039](0039-toolchain-pixi-hatchling-ruff.md)).
Only a test at the declared floors shows that nothing hashed depends on such versions.

The golden-ID comparison, run across Python versions on Linux, also stands in for the check across platforms, which is deferred while macOS is untested ([ADR 0007](0007-supported-platforms-and-python-versions.md)).

The floors first proposed for provsnap were the newest releases when the floors were proposed, such as `pyarrow>=26`, whose 26.0.0 release is dated 2026-10-09 ([pyarrow on PyPI](https://pypi.org/project/pyarrow/#history)).
A `pyarrow` older than that floor often reaches target users' environments through other packages.

Pixi groups environments into solve groups: "The solve group is used to group environments together at the solve stage," so that environments in one group "will have exactly the same dependency versions when they share a dependency" ([pixi multi-environment](https://pixi.prefix.dev/latest/workspace/multi_environment/)).
Python is itself a dependency that every environment shares, so all the environments in one solve group run the same Python version, and test environments for different Python versions need different solve groups.
The question is how to group the environments so that the tools see the versions under test, and how to choose the floors.

## Decision Drivers

- Every declared floor is tested at every gate run.
- The floors are as low as the tests allow, so that provsnap installs beside older packages.
- The tools that import provsnap see exactly the versions that one test environment tests.
- Tools that never import provsnap cannot move the versions under test.
- The determinism check spans Python versions and dependency versions.
- The gate stays one command, `pixi run check`.

## Prior Art and Market

For lower-bound testing, `uv` can resolve to the lowest versions: with `--resolution lowest`, `uv` "will install the lowest possible version for all dependencies," and `--resolution lowest-direct` "will use the lowest compatible versions for all direct dependencies."
Its documentation recommends both in continuous integration (CI) for libraries, "to ensure compatibility with the declared lower bounds" ([`uv` resolution](https://docs.astral.sh/uv/concepts/resolution/)).
Our `py312-min` environment does the same for the direct runtime dependencies, with explicit `==` pins in a `min` feature, and a unit test keeps those pins equal to the declared floors.

For support windows, the Scientific Python ecosystem has [SPEC 0](https://scientific-python.org/specs/spec-0000/), a specification for minimum supported dependencies.
It recommends that "Support for Python versions be dropped 3 years after their initial release" and that "Support for core package dependencies be dropped 2 years after their initial release."
Its grounds are that "Limiting the scope of supported dependencies is an effective way for packages to limit maintenance burden."
SPEC 0 asks that support for a core dependency be dropped two years after its release, and the SPEC page lists NumPy, SciPy, and xarray among its endorsers.
SPEC 0 does not cover `pyarrow`, `pydantic`, or `anyio`.
SPEC 0 sets floors by calendar; we set them by test.
The two methods can be combined: SPEC 0 says how old a floor may be, and the floor test says whether it works.

For test matrices, tox is "a generic virtual environment management and test command line tool," used for "running your tests in each of the environments" ([tox documentation](https://tox.wiki/en/latest/)).
Nox "automates testing in multiple Python environments" and is configured in a `noxfile.py` ([Nox documentation](https://nox.thea.codes/en/stable/)).
A Nox session can run "against multiple Python interpreters," and Nox can create environments with venv, `uv`, `conda`, mamba, micromamba, rattler, or virtualenv ([Nox configuration](https://nox.thea.codes/en/stable/config.html)).
Last, pixi's own documentation names "Testing of multiple package versions, e.g. `py39` and `py310`" as a use of multiple environments ([pixi multi-environment](https://pixi.prefix.dev/latest/workspace/multi_environment/)).

| Approach | Matrix defined in | Lowest versions | Conda packages |
| --- | --- | --- | --- |
| `pixi` environments and solve groups (ours) | `pixi.toml` | `==` pins in a `min` feature, checked by a unit test | yes, conda-forge |
| `uv` | the command line, for example in CI | `--resolution lowest` or `lowest-direct` | not described |
| Nox | `noxfile.py` sessions | Not described in the cited pages | `conda`, mamba, micromamba, and rattler backends |

We leave tox out of the table because the page we cite describes only its purpose.

## Considered Options

1. Per-version solve groups, a `py312-min` floor environment, tools in the `py314` group, tool-only environments outside every group, floors set by test, and a golden-ID comparison across all five test environments (chosen).
2. Testing only the newest version of each dependency.
3. Floors equal to the newest releases.
4. A determinism check across Python versions only.

## Decision Outcome

We chose option 1.
It is the only option in which every floor is tested at every gate run, the floors are set by test, and the golden-ID comparison spans both Python versions and dependency versions.

### Rules

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md) sets out the environments: one per supported Python, `py312-min`, and separate tool environments.
  This record adds how they are grouped and tested.
- `py312`, `py313`, `py314`, and `py315` each have their own solve group.
  `py312-min` has its own as well, and it pins every runtime dependency to its declared floor on Python 3.12.
- `default`, `lint`, `mutation`, and `croissant` run on Python 3.14 in the `py314` solve group, so their tools see the versions that the `py314` tests use.
- `audit`, `build`, and `docs` are tool-only environments.
  They never import provsnap, so they leave out the default feature and stay outside every solve group.
  `docs` needs no import because `mkdocstrings` reads `src/` statically, through Griffe, which "is able to visit the Abstract Syntax Tree (AST) of the source code" ([mkdocstrings-python on PyPI](https://pypi.org/project/mkdocstrings-python/); [ADR 0048](0048-docs-toolchain.md)).
- `pixi run check` runs the full suite in all five test environments, `py312-min` included.
- We set each runtime dependency's floor to the oldest version that passes the suite in `py312-min`.
- The `golden-ids` task, part of `pixi run check`, builds the golden lock from the committed fixtures with the pure core alone, once in each test environment.
  It fails unless every environment writes the same `content` and the committed IDs.

### Consequences

- Good: a floor that stops working is found by the next gate run, not at a release.
- Good: floors set by test widen the set of environments that can install provsnap at no cost in guarantees.
- Good: the golden-ID comparison spans dependency versions as well as Python versions, with the floors in `py312-min` and the locked versions elsewhere.
- Good: tool-only environments cannot move the versions under test.
- Bad: each environment adds a solve to `pixi.lock` and time to the gate.
- Bad: a floor appears three times: in `[project].dependencies`, in the `[dependencies]` table of `pixi.toml`, and as the `min` pin.
  A unit test, `tests/unit/test_dependency_pins.py`, keeps the three in agreement ([ADR 0039](0039-toolchain-pixi-hatchling-ruff.md)).
- Risk: an update that downgrades a tested package to fit a tool also changes what the `py314` tests run, because the tools share the `py314` solve group, and such a downgrade must be investigated.
  We would notice it in the lock diff of the update.
- Risk: `py312-min` pins only the direct runtime dependencies; their own dependencies resolve to what conda-forge offers for those pins, so a floor of a transitive dependency is not tested.

### Confirmation

- `pixi run check` runs `test-all`, which runs `pytest` in `py312`, `py313`, `py314`, `py315`, and `py312-min`, and then `golden-ids`.
- `tests/unit/test_dependency_pins.py` fails if a `min` pin differs from its declared floor or if the conda-forge and PyPI copies of a range differ.
- `golden-ids` runs `tests/golden/builder.py` under `python -I` in each test environment and compares the results with each other and with `tests/golden/golden-ids.json`.
  The builder installs an audit hook that fails on any socket event.
- Review checks the lock diff of each dependency update for a downgrade in the `py314` solve group.

## Pros and Cons of the Options

### Solve Groups, a Floor Environment, and Floors Set by Test (Chosen)

Group environments by Python version, test the floors in `py312-min`, and lower each floor to the oldest version that passes.

- Good, because every declared floor is tested at every gate run.
- Good, because low floors let provsnap install beside older packages that users already hold.
- Good, because the golden-ID comparison then covers dependency versions.
- Bad, because finding the oldest passing version of each dependency is work that must be repeated when the code starts to use a newer feature.
- Bad, because each test environment adds time to the gate.

### Testing Only the Newest Version of Each Dependency

Run the suite only against the versions in the lock.

- Good, because the lock has fewer solves and the gate is faster.
- Bad, because users who install the declared floors would run combinations that no test covers.

### Floors Equal to the Newest Releases

Declare each floor as the newest release at the time of writing, as first proposed.

- Good, because the floors would be close to the locked versions, so less can differ.
- Bad, because provsnap would refuse to install beside an older `pyarrow` that another package needs.

### A Determinism Check Across Python Versions Only

Compare golden IDs across `py312` to `py315`, without the floor environment.

- Good, because it needs one environment fewer.
- Bad, because it would miss a hashed output that depends on a dependency's version.

## Open Questions and Further Research

- We do not know the oldest passing version of each runtime dependency.
  That gap matters because the floors decide which user environments can install provsnap.
  For `pyarrow`, our probe of 2026-11-27 found that everything tested behaved the same on `pyarrow` 18.1.0 apart from Parquet file bytes, so 18.1.0 is the first candidate to test in `py312-min`.
  We would find out by bisecting each dependency's releases in `py312-min`, one dependency at a time, and recording the oldest version that passes the full suite and `golden-ids`.
  A first lower limit to try comes from the two-year window of SPEC 0, borrowed by analogy ([SPEC 0](https://scientific-python.org/specs/spec-0000/)) (research priority: high).
- We have not surveyed which `pyarrow`, `pydantic`, and `anyio` versions our target users' environments hold, for example in common `conda` environments for structural biology and cheminformatics.
  A survey of recent environment files in public research repositories would show how low the floors need to go (research priority: medium).
- `py312-min` tests the floors of direct dependencies only.
  We do not know whether a transitive dependency at its own floor would change a hashed output.
  A trial run of the golden fixtures under the `--resolution lowest` option of `uv`, which lowers every dependency ([`uv` resolution](https://docs.astral.sh/uv/concepts/resolution/)), would show whether a second floor environment is worth adding (research priority: medium).
- The determinism check runs on Linux only while macOS is untested ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
  We would extend `golden-ids` to macOS when a macOS machine joins the gate (research priority: medium).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the toolchain and the environments this record groups.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): the supported Python versions and platforms.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of, which `golden-ids` checks.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): `pixi run check` as the gate.
- [ADR 0048](0048-docs-toolchain.md): the tool-only `docs` environment.
- [ADR 0056](0056-dependency-updates.md): the dependency updates whose lock diffs are reviewed.

## References

1. [Multi Environment - Pixi](https://pixi.prefix.dev/latest/workspace/multi_environment/).
   prefix.dev, latest documentation.
   Accessed 2026-11-28.
2. [Resolution | uv](https://docs.astral.sh/uv/concepts/resolution/).
   Astral, latest documentation.
   Accessed 2026-11-28.
3. [SPEC 0: Minimum Supported Dependencies](https://scientific-python.org/specs/spec-0000/).
   Scientific Python (Andreas C.
   Mueller and others).
   Accessed 2026-11-28.
4. [tox documentation](https://tox.wiki/en/latest/).
   tox-dev, latest documentation.
   Accessed 2026-11-28.
5. [Welcome to Nox](https://nox.thea.codes/en/stable/).
   Nox project, stable documentation.
   Accessed 2026-11-28.
6. [Configuration & API - Nox](https://nox.thea.codes/en/stable/config.html).
   Nox project, stable documentation.
   Accessed 2026-11-28.
7. [pyarrow on PyPI (release history)](https://pypi.org/project/pyarrow/#history).
   Apache Arrow project, 26.0.0 (2026-10-09).
   Accessed 2026-11-28.
8. [mkdocstrings-python on PyPI](https://pypi.org/project/mkdocstrings-python/).
   mkdocstrings project, version 2.0.11 (2026-11-12).
   Accessed 2026-11-28.
