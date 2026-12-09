# ADR 0012: Typer, Pinned, with a CLI Contract Test

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap's CLI uses `typer` for release 0.1 of provsnap, declared as `typer>=0.29.3,<0.30`, and we treat each `typer` minor release as a breaking upgrade made on its own branch.
Only `provsnap.cli` imports `typer`, and a framework-independent contract test runs each command in a subprocess and asserts its exit code and the shape of its `--json` output.
We revisit a switch to `argparse` only if users report a resolver conflict.
The contract test is what makes the choice safe: it costs one test module and turns a change of framework into a small change.

## Context and Problem Statement

Provsnap is a command-line tool and a Python library, and its CLI is built on `typer`.
The `typer` package moves quickly: it shipped four minor releases between May and November 2026, 0.26.0 on 2026-05-26, 0.27.0 on 2026-07-15, 0.28.0 on 2026-11-06, and 0.29.0 on 2026-11-09, according to its [release notes](https://typer.tiangolo.com/release-notes/).
Since 0.26.0, "Typer no longer depends on Click as a third party dependency, it vendors (includes the source code of) Click", and its [documentation](https://typer.tiangolo.com/tutorial/click/) says it "will reduce, simplify and refactor parts of the vendored Click code".
It vendors a fork of Click 8.3.1, while upstream Click had reached [8.5.1](https://pypi.org/project/click/), released 2026-11-06.
Since 0.29.0, "Pydantic `>=2.5.3` is now a required dependency", so `typer` validates through `pydantic`.

Any cap on `typer`, ours included, lands in the dependency metadata of every environment that installs provsnap, because provsnap is also a library.
A cap causes a resolver conflict whenever another package in a user's environment needs a different minor release of `typer`.
Avoiding such conflicts under a cap would take one provsnap release per minor release of `typer`.
Henry Schreiner's essay [Should You Use Upper Bound Version Constraints?](https://iscinumpy.dev/post/bound-version-constraints/)
states the cost: "Anyone can fix a missing cap, but users cannot fix an over restrictive cap causing solver errors."

The defaults of `typer` also bear on the exit codes of provsnap ([ADR 0013](0013-exit-codes-and-error-model.md)).
In a prototype, a usage error exited with 2, and an uncaught exception or `typer.Abort()` exited with 1.
Click's [documentation](https://click.palletsprojects.com/en/stable/exceptions/) gives the same convention: on incorrect input "the program returns exit code 2", and on abort it should "exit with code `1`".

The alternative to a cap is `argparse`, from the standard library, which could cover the eight or nine commands of provsnap with no dependency, at a cost, by our estimate, of roughly 150 more lines and less convenient typing.

## Decision Drivers

- Each command's exit code and `--json` output must stay fixed across releases, because CI jobs depend on them.
- The CLI framework must be replaceable without touching anything outside the CLI package.
- A dependency cap in a library's metadata should cause as few resolver conflicts as possible.
- Command definitions should be typed and short.
- A framework upgrade should be a reviewed change, not a side effect of a lock refresh.
- The CLI adds as little install weight as practical.

## Prior Art and Market

[`argparse`](https://docs.python.org/3/library/argparse.html) "is the default recommended standard library module for implementing basic command line applications", and on invalid arguments it will "exit with a status code of 2".
[Click](https://click.palletsprojects.com/en/stable/exceptions/) is the framework whose code `typer` vendors; it uses exit 2 for usage errors and 1 for an abort.
[Typer](https://pypi.org/project/typer/) describes itself as "Based on Python type hints", and it now depends on `rich`, `pydantic`, `shellingham`, and `annotated-doc`, not on Click.
[Cyclopts](https://cyclopts.readthedocs.io/en/stable/) presents itself against `typer` ("Cyclopts is what you thought Typer was") and adds support for union types and docstrings; its current release is [5.5.3](https://pypi.org/project/cyclopts/).
[Python Fire](https://github.com/google/python-fire) generates a CLI "from absolutely any Python object", which gives little control over the command surface.

| Framework | Typed commands | Runtime dependencies | Usage-error exit | Release pace in 2026 | Fit for a fixed CLI contract |
| --- | --- | --- | --- | --- | --- |
| `argparse` | No, values typed by hand | None, standard library | 2 | With Python | Good, with more code |
| Click 8.5 | Through decorators | Not surveyed | 2 | 8.4.0, 8.5.0, 8.5.1 | Good |
| `typer` 0.29 | Yes, from type hints | `rich`, `pydantic`, `shellingham`, `annotated-doc` | 2 (our prototype) | Four minor releases | Good, with a pin |
| Cyclopts 5.5 | Yes, from type hints, unions included | Not surveyed | Not surveyed | Not surveyed | Not evaluated |
| Python Fire | Inferred from objects | Not surveyed | Not surveyed | Not surveyed | Poor, the surface follows the code |

The framework also sets how its CLI is tested: the `typer` project's own [testing guide](https://typer.tiangolo.com/tutorial/testing/) tests a CLI with a `CliRunner` that will "invoke" the application in process and check `result.exit_code`.
That runner belongs to the framework, so a test written with it would have to be rewritten after a change of framework.
[`pytest-console-scripts`](https://github.com/kvas-it/pytest-console-scripts) runs installed console scripts `inprocess`, `subprocess`, or `both`.
[Cram](https://bitheap.org/cram/) writes tests that "look like snippets of interactive shell sessions" and compares output; [`trycmd`](https://docs.rs/trycmd/latest/trycmd/), in Rust, does the same with an expected exit status per case.
[`syrupy`](https://github.com/syrupy-project/syrupy), a "zero-dependency pytest snapshot plugin", stores expected outputs as snapshots.
Our contract test takes the subprocess approach and asserts the shape of the JSON output, not all of its text, so that it survives a framework change and changes in help formatting.

That contract test matters because we expect CI users and companies that gate jobs on `provsnap verify` or `provsnap licenses` to depend on the exit codes and the JSON shape.
Users who install provsnap into a shared environment, such as a lab's `conda` environment that also holds other `typer`-based tools, are the ones a cap can block.

## Considered Options

1. `typer`, pinned to one minor release, imported only by `provsnap.cli`, with a framework-independent contract test (chosen).
2. `argparse` from the standard library.
3. The pin without a contract test.

## Decision Outcome

We chose option 1.
`typer` gives shorter typed command code than `argparse`, and the contract test removes most of the risk of keeping it: if the cap causes a conflict, the switch to `argparse` is a change inside `provsnap.cli`, checked by the same test.
The pin makes each `typer` upgrade a reviewed branch.

### Rules

- The CLI uses `typer` for 0.1, declared as `typer>=0.29.3,<0.30`.
- We treat each minor release of `typer` as a breaking upgrade, made on its own branch.
- Only `provsnap.cli` and its submodules import `typer`.
  The layering guard enforces this ([ADR 0045](0045-test-guards.md)).
- A contract test, `tests/contract/test_cli_contract.py`, runs each command in a subprocess and asserts its exit code and the shape of its `--json` output.
  It is independent of the CLI framework.
- The pin applies from M0, and the contract test arrives with the CLI skeleton in M3a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- We revisit a switch to `argparse` only if users report a resolver conflict.

### Consequences

- Good: the contract test costs one test module, and it makes a switch to `argparse` a small change if the cap causes trouble.
- Good: replacing `typer` touches `provsnap.cli` alone, because only that package imports it.
- Good: the vendored Click means provsnap cannot conflict with a user's Click version through `typer`.
- Bad: a user whose environment needs another minor release of `typer` cannot install provsnap beside it until provsnap moves its cap.
- Bad: each new minor release of `typer` costs an upgrade branch, and after 0.1 it may cost a release.
  At the pace of 2026, four minor releases in about six months, that is several branches a year.
- Bad: `typer` now requires `pydantic`, so its own constraint on `pydantic` meets the cap of [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md) in every environment.
- Risk: the vendored Click diverges from upstream, so a Click fix may never reach `typer`; we would notice through a CLI bug that upstream Click has fixed.

### Confirmation

- `pyproject.toml` declares `typer>=0.29.3,<0.30`.
- `tests/_guards/layering.py` fails if a module outside `provsnap.cli` imports `typer`.
- `tests/contract/test_cli_contract.py` does not exist yet; it arrives in M3a with the CLI skeleton.
  Until then, nothing checks the exit codes or the JSON shapes.

## Pros and Cons of the Options

### Typer, Pinned, with a Contract Test

`typer>=0.29.3,<0.30`, imported by `provsnap.cli` only, with a subprocess contract test.

- Good, because commands are typed functions, with the least code.
- Good, because the contract test holds behavior fixed whatever the framework.
- Good, because the layering guard keeps the framework replaceable.
- Bad, because the cap can block installation beside another `typer` release.
- Bad, because `typer` brings `rich`, `pydantic`, `shellingham`, and `annotated-doc`.

### The Standard Library's `argparse`

Write the eight or nine commands with `argparse`.

- Good, because it needs no dependency and imposes no cap on users.
- Good, because its usage errors already exit 2, as ours must.
- Bad, because by our estimate it takes roughly 150 more lines, and its typing is less convenient.
- Neutral, because we kept `typer` for 0.1, with the contract test, and we revisit the choice only if a conflict is reported.

### The Pin Without a Contract Test

`typer>=0.29.3,<0.30`, with tests through the `CliRunner` of `typer` only.

- Good, because it saves one test module.
- Bad, because a change of framework would then have no test that holds each command's exit code and JSON output fixed.
- Bad, because in-process tests do not see what a subprocess sees, such as an import error before `main`, or the exit code 130 after `SIGINT`.

## Open Questions and Further Research

- How often would the cap conflict in practice?
  A survey of which widely installed scientific Python packages depend on `typer`, and with what bounds, would estimate how many users the cap can block.
  We have not done that survey.
  (research priority: medium)
- Does the vendored Click in `typer` track upstream fixes?
  We would compare `typer/_click/` with the Click release it came from at each `typer` upgrade, and read the diff for behavior that touches exit codes or output.
  (research priority: low)
- Is Cyclopts a better fit than `typer`?
  It supports union types and docstrings, and its dependency list and release pace are unknown to us.
  A spike that writes two provsnap commands in Cyclopts and runs the contract test against them would compare them on our drivers.
  The decision stands unless users report a conflict.
  (research priority: low)
- Should the contract test also snapshot help text and human-readable output?
  It would catch more change, at the price of failing on help text, which changes with every framework and is what the test is meant to survive.
  We would look at how `trycmd` and `syrupy` users separate stable output from cosmetic output.
  (research priority: low)

## Related Decisions

- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the `pydantic` cap, which the `pydantic` dependency of `typer` meets.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes the contract test asserts.
- [ADR 0045](0045-test-guards.md): the layering guard that keeps `typer` inside `provsnap.cli`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): M3a, where the contract test arrives.
- [ADR 0056](0056-dependency-updates.md): how dependency upgrades, those of `typer` included, reach the repository.

## References

1. [Typer: Release Notes](https://typer.tiangolo.com/release-notes/).
   Sebastián Ramírez, latest 0.29.3.
   Accessed 2026-11-28.
2. [Typer: Typer and Click](https://typer.tiangolo.com/tutorial/click/).
   Sebastián Ramírez, current docs.
   Accessed 2026-11-28.
3. [click on PyPI](https://pypi.org/project/click/).
   Pallets, version 8.5.1.
   Accessed 2026-11-28.
4. [Should You Use Upper Bound Version Constraints?](https://iscinumpy.dev/post/bound-version-constraints/).
   Henry Schreiner, 2021-12-09, updated 2026-06-09.
   Accessed 2026-11-28.
5. [Click: Exception Handling and Exit Codes](https://click.palletsprojects.com/en/stable/exceptions/).
   Pallets, Click documentation.
   Accessed 2026-11-28.
6. [argparse](https://docs.python.org/3/library/argparse.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-11-28.
7. [typer on PyPI](https://pypi.org/project/typer/).
   Python Package Index, version 0.29.3.
   Accessed 2026-11-28.
8. [Cyclopts documentation](https://cyclopts.readthedocs.io/en/stable/).
   Cyclopts project, stable docs.
   Accessed 2026-11-28.
9. [cyclopts on PyPI](https://pypi.org/project/cyclopts/).
   Python Package Index, version 5.5.3.
   Accessed 2026-11-28.
10. [Python Fire](https://github.com/google/python-fire).
    Google, repository README.
    Accessed 2026-11-28.
11. [Typer: Testing](https://typer.tiangolo.com/tutorial/testing/).
    Sebastián Ramírez, current docs.
    Accessed 2026-11-28.
12. [pytest-console-scripts](https://github.com/kvas-it/pytest-console-scripts).
    Vasily Kuznetsov, repository README.
    Accessed 2026-11-28.
13. [Cram](https://bitheap.org/cram/).
    Brodie Rao, version 0.7.
    Accessed 2026-11-28.
14. [trycmd](https://docs.rs/trycmd/latest/trycmd/).
    assert-rs, version 1.2.1.
    Accessed 2026-11-28.
15. [syrupy](https://github.com/syrupy-project/syrupy).
    syrupy project, repository README.
    Accessed 2026-11-28.
