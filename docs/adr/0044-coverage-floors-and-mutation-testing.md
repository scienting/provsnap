# ADR 0044: Coverage Floors and Mutation Testing

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Coverage is measured with branch measurement on, with floors of 95% on `src/provsnap/_core/` and 90% on the whole package, enforced on Python 3.12 by the local gate.
For mutation testing, `mutmut` 3.8.1 mutates `_core/`.
In the canonicalization, licensing, dates, and diff modules, every surviving mutant (a mutant that no test fails on) must be killed or annotated with a reason; elsewhere in `_core/`, the mutation score must stay at or above a ratcheted 85%.
We chose both because coverage shows only what the tests execute, while mutation testing shows whether the tests notice a wrong hash or license verdict.

## Context and Problem Statement

Coverage shows which lines and branches the tests execute, not whether the tests would notice if that code were wrong.
For provsnap the costly failure is a hash or a license verdict that is wrong in the same way every time, which every determinism test would still pass.
Mutation testing measures what coverage cannot: it changes the code in small ways, one mutant at a time, and checks that some test fails.
Petrović and Ivanković describe mutation testing as a method that "is widely considered the strongest test criterion in terms of finding the most faults" ([State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/)).

The coverage figure itself is a ratio: with branch measurement on, `coverage.py` counts each line and each branch destination as an "execution opportunity," and the total is `(covered_lines + covered_branches) / (num_statements + num_branches)` ([`coverage.py` branch coverage](https://coverage.readthedocs.io/en/latest/branch.html); [`coverage.py` FAQ](https://coverage.readthedocs.io/en/latest/faq.html)).

Coverage figures also depend on the interpreter.
The `coverage.py` FAQ notes that "Different versions of Python report execution on different lines" ([`coverage.py` FAQ](https://coverage.readthedocs.io/en/latest/faq.html)).
Our probe of 2026-11-27 showed `coverage` counting 25 statements in a file on Python 3.12 and 24 in the same file on 3.15, so a floor checked against a figure merged across versions would be ambiguous.

## Decision Drivers

- The tests must notice a wrong hash or license verdict, not only execute the code that computes it.
- A surviving mutant in the canonicalization, licensing, dates, and diff modules is named and reviewed, not hidden in a percentage.
- Floors are unambiguous: one interpreter, two decimals, branch measurement on.
- Mutation runs are repeatable, so a mutant's verdict does not depend on random examples or on a hash seed that nobody recorded.
- The gate runs early, when the hashing code lands, not only before a release.
- The tools install from the same lock as everything else, or from PyPI where conda-forge's build is broken.

## Prior Art and Market

Inozemtseva and Holmes studied coverage and test effectiveness in large Java programs, in a peer-reviewed ICSE 2014 paper, from the International Conference on Software Engineering.
They report that "the correlation between coverage and effectiveness drops when suite size is controlled for."
They also write that "While coverage measures are useful for identifying under-tested parts of a program, … high coverage does not indicate that a test suite is effective" ([Inozemtseva and Holmes, as quoted by The Morning Paper](https://blog.acolyer.org/2014/10/21/coverage-is-not-strongly-correlated-with-test-suite-effectiveness/)).
We read this finding as support for a coverage floor that finds under-tested code, with mutation testing as the measure of whether the tests check anything.

Just and colleagues asked whether mutants can stand in for real faults, in a peer-reviewed FSE 2014 paper, from the Foundations of Software Engineering conference.
They write that "there is little experimental evidence to support the use of mutants as a replacement for real faults."
Their experiments "used 357 real faults in 5 open-source applications that comprise a total of 321,000 lines of code."
The results show "a statistically significant correlation between mutant detection and real fault detection, independently of code coverage," and they "reveal some inherent limitations" ([Just et al., 2014](https://homes.cs.washington.edu/~mernst/pubs/mutation-effectiveness-fse2014-abstract.html)).
The applications studied are not provsnap, so the result supports the method in general and gives no number for provsnap.

Beyond the validity of mutants lies their cost at scale.
Petrović and Ivanković report that at Google "Traditional mutation analysis is computationally prohibitive," so they describe "a diff-based probabilistic approach" that omits "lines of code without statement coverage" and "arid" lines.
They "focus on a code-review based approach," and the system "is used by 6,000 engineers in Google on all code changes they author or review."
Their paper is a peer-reviewed one from ICSE-SEIP 2018, the Software Engineering in Practice track of ICSE ([State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/)).
Our rule for the canonicalization, licensing, dates, and diff modules resembles Google's system in one respect: it treats each surviving mutant as a finding to review rather than a fraction of a score.

The Python mutation tools we compared are these:

| Tool | Version | conda-forge | How it runs | Notes |
| --- | --- | --- | --- | --- |
| `mutmut` | 3.8.1 (chosen); 3.9.0 released 2026-11-28 | 3.8.0 only ([conda-forge](https://api.anaconda.org/package/conda-forge/mutmut)) | Retests only "mutants in functions whose source changed" ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)) | Its documentation points to mutmut 2 "to mutate code outside of functions" ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)) |
| `cosmic-ray` | 8.9.0 | not packaged ([conda-forge lookup](https://api.anaconda.org/package/conda-forge/cosmic-ray)) | Runs "your test suite for each change" ([cosmic-ray docs](https://cosmic-ray.readthedocs.io/en/latest/)) | classifiers 3.9 to 3.13 ([PyPI](https://pypi.org/project/cosmic-ray/)); requires `aiohttp`, `gitpython`, and `sqlalchemy` ([PyPI JSON](https://pypi.org/pypi/cosmic-ray/json)) |
| `pytest-gremlins` | 1.15.0 | not packaged ([conda-forge lookup](https://api.anaconda.org/package/conda-forge/pytest-gremlins)) | "Mutation switching eliminates file I/O and module reloads" ([PyPI](https://pypi.org/project/pytest-gremlins/)) | "3 - Alpha," one maintainer listed ([PyPI](https://pypi.org/project/pytest-gremlins/)) |

Of these tools, `mutmut` 3.8.1 fixed "stats collection crashing with pytest 9.2" ([mutmut history](https://github.com/boxed/mutmut/blob/main/HISTORY.rst)).
Its pragma `# pragma: no mutate` disables "mutation on this single line" ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)).

Mutation runs need repeatable verdicts, and Hypothesis offers a setting for that: its `derandomize` setting, when true, seeds its generator "using a hash of the test function," and "The default max examples is 100" ([Hypothesis settings](https://hypothesis.readthedocs.io/en/latest/reference/api.html)).

## Considered Options

1. Branch-coverage floors of 95% on `_core/` and 90% on the package, on Python 3.12, plus `mutmut` with zero unexplained survivors in four modules and an 85% ratcheted floor elsewhere in `_core/` (chosen).
2. A 95% floor on `_core/` only, as first planned.
3. A 100% floor on `_core/` and 95% on the whole package.
4. One mutation score for all of `_core/`, with every survivor also killed or annotated.
5. `cosmic-ray` 8.9.0.
6. `pytest-gremlins` 1.15.0.
7. `mutmut` from conda-forge.
8. Mutation testing only before releases.

## Decision Outcome

We chose option 1.
Branch measurement on one interpreter gives unambiguous floors, and mutation testing shows that the tests notice changes.
The rule of zero unexplained survivors brings every survivor in the canonicalization, licensing, dates, and diff modules to review, and the ratchet keeps the rest of `_core/` from slipping without demanding the same review of every module.

### Rules

- **Coverage floors:** Coverage is measured with branch measurement on, so each total counts statements and branches together.
  The floors are 95% on `src/provsnap/_core/` and 90% on the whole package, enforced on Python 3.12 only, by the `cov` task in the local gate.
  The `cov` task reports figures to two decimals, so 89.5% does not round up to a pass.
  The `_core/` floor binds as soon as that directory exists.
- **Mutation testing:** `mutmut` 3.8.1, installed from PyPI, mutates the code in `_core/`.
    - In the canonicalization, licensing, dates, and diff modules (`canonical.py`, `licensing.py`, `dates.py`, and `diffing.py`), the gate is zero unexplained survivors.
      Every surviving mutant is either killed by a new test or marked `# pragma: no mutate` with a one-line reason.
    - Elsewhere in `_core/`, the mutation score, killed plus timed-out mutants over all mutants, must stay at or above a floor of 85%, which we raise as the score improves.
    - We take the first baseline when `_core/` gains its first code.
      The mutation gate then runs at every milestone whose changes touch `_core/`, and before each minor release.
    - Mutation runs use a fixed Hypothesis profile, derandomized and with 25 examples instead of the default 100, so each mutant's verdict is repeatable.
      The profile also sets no deadline and suppresses the `too_slow` health check, which keeps slower mutated code from being counted as killed.
    - `pixi run mutation` starts `mutmut` through the launcher that exports and prints a random hash seed ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), so a run's verdicts repeat when that seed is set again.
      Python takes the hash seed from `PYTHONHASHSEED` when an interpreter starts ([ADR 0029](0029-determinism-scope.md)), and `mutmut` 3.8.1 runs every mutant's tests with `pytest.main` in its own process or in a process forked from it, never in a new interpreter, as its source shows (`mutmut/runners/harness.py` and `mutmut/workers/isolation.py`).
      So every mutant's tests in a run hash with the one printed seed.
    - `mutmut` does not mutate class bodies, as its documentation implies by pointing to mutmut 2 "to mutate code outside of functions" ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)), so the `pydantic` model settings (`ConfigDict`) get explicit tests of their own.

### Consequences

- Good: a surviving mutant in the hashing or licensing code is a named, untested behavior.
  Each pragma is an explicit, reviewable claim that a mutant is harmless or equivalent.
- Good: mutation runs are repeatable, because the Hypothesis profile is derandomized and each run prints the hash seed that repeats it.
- Bad: mutation runs cost time.
  `mutmut` ran 27 mutants a second in our probe of 2026-11-27, on a small module that gave 29 mutants, and retests only functions whose source changed ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)): a run per milestone is affordable.
- Bad: enforcing coverage on one interpreter can miss code that runs only on another.
  The tests themselves still run on every supported version.
- Risk: mutation testing shows only that the tests notice a change.
  Deciding which behavior is correct is the job of the normative specification and its known-answer vectors ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Risk: 25 examples per property test find fewer counterexamples than 100, so a mutant that only a rare input exposes may survive; the regular gate still runs its own profile.
- Risk: `mutmut` 3 does not mutate code outside functions; its documentation points to mutmut 2 for that ([mutmut docs](https://mutmut.readthedocs.io/en/latest/)), so a constant at module level is not mutated and needs a test of its own.

### Confirmation

- `pixi run check` runs `cov` on Python 3.12.
  The task runs `pytest --cov` with the 90% `fail_under` and two-decimal `precision` from `.coveragerc.toml`, then `coverage report --include='src/provsnap/_core/*' --fail-under=95` when `src/provsnap/_core` exists.
  `coverage.py` compares with "the greater of `[report] precision` and the number of decimal places" in the threshold ([`coverage.py` configuration](https://coverage.readthedocs.io/en/latest/config.html)), which is what makes 89.5% fail.
- `pixi run mutation` runs `mutmut run`, through `tests/_guards/hash_seed.py`, and then `mutmut export-cicd-stats`, with the `mutation` Hypothesis profile.
  `setup.cfg` limits mutation to `src/provsnap/_core/*` and selects `tests/unit/core` and `tests/property`.
- The mutation gate is not part of `pixi run check`, and no task or script yet fails it.
  A script would enforce the gate by reading the exported statistics and failing on an unannotated survivor in the four modules, or on a score below the floor elsewhere.
- Review checks each `# pragma: no mutate` for its one-line reason.

## Pros and Cons of the Options

### Branch Floors and `mutmut` with Two Rules (Chosen)

Floors of 95% and 90% on Python 3.12; zero unexplained survivors in four modules and an 85% ratchet elsewhere in `_core/`.

- Good, because each rule is meaningful where it applies: every survivor in the critical modules is reviewed, and the rest of `_core/` cannot slip.
- Good, because `mutmut` is pytest-native and incremental.
- Bad, because the four-module list must be kept current as `_core/` grows.
- Bad, because `mutmut` 3.8.1 comes from PyPI, outside the conda-forge packages.

### A 95% Floor on `_core/` Only, as First Planned

Enforce a floor on the pure core and none on the rest of the package.

- Good, because it puts the effort where provsnap's hashing and licensing code lives.
- Bad, because the engine and adapters could go untested without any gate noticing; we chose to add a 90% floor on the whole package.

### A 100% Floor on `_core/` and 95% on the Whole Package

Demand every line and branch of the pure core.

- Good, because every line and branch of the core would run under test.
- Bad, because a 100% floor forces tests or pragmas for unreachable defensive branches, and coverage is a weak measure of effectiveness ([Inozemtseva and Holmes, as quoted by The Morning Paper](https://blog.acolyer.org/2014/10/21/coverage-is-not-strongly-correlated-with-test-suite-effectiveness/)); we chose 95% and 90%.

### One Mutation Score for All of `_core/`, with Every Survivor Also Killed or Annotated

A single 85% floor across `_core/`, plus the rule that every survivor is handled.

- Bad, because the two rules conflict: once every survivor is handled, the score is 100% by construction.
- Bad, because a percentage also hides which mutant survived.

### `cosmic-ray` 8.9.0

An active mutation tool that runs the suite for each mutant.

- Good, because it is active, with a release on 2026-11-10 ([cosmic-ray on PyPI](https://pypi.org/project/cosmic-ray/)).
- Bad, because it is not on conda-forge ([conda-forge lookup](https://api.anaconda.org/package/conda-forge/cosmic-ray)), and its classifiers stop at Python 3.13 ([cosmic-ray on PyPI](https://pypi.org/project/cosmic-ray/)).
- Bad, because it pulls in `sqlalchemy`, `aiohttp`, and `gitpython` ([PyPI JSON](https://pypi.org/pypi/cosmic-ray/json)), and it runs the whole test suite for each mutant ([cosmic-ray docs](https://cosmic-ray.readthedocs.io/en/latest/)).

### `pytest-gremlins` 1.15.0

A pytest plugin, run as `pytest --gremlins`, that switches mutations on in place rather than rewriting files.

- Good, because, unlike `mutmut`, it mutates class-body settings, as our probe of 2026-11-27 showed with `strict=True` and `frozen=True`.
- Bad, because it is alpha, has one maintainer, and is not on conda-forge ([pytest-gremlins on PyPI](https://pypi.org/project/pytest-gremlins/); [conda-forge lookup](https://api.anaconda.org/package/conda-forge/pytest-gremlins)).

### Installing `mutmut` from Conda-Forge

Install `mutmut` from conda-forge, like every other tool.

- Good, because every tool would come from one channel.
- Bad, because its build there is 3.8.0 ([conda-forge](https://api.anaconda.org/package/conda-forge/mutmut)), which crashes with pytest 9.2.
  Version 3.8.1 fixes the crash and is on PyPI only ([mutmut history](https://github.com/boxed/mutmut/blob/main/HISTORY.rst)).

### Mutation Testing Only Before Releases

Run the mutation gate as part of release preparation.

- Good, because it costs the least time.
- Bad, because the first enforced run would then come long after the hashing code lands.

## Open Questions and Further Research

- `mutmut` 3.9.0 was released on 2026-11-28 ([mutmut on PyPI](https://pypi.org/project/mutmut/)), and it adds settings such as `disable_mutation_types` and `mutants_dir` ([mutmut history](https://github.com/boxed/mutmut/blob/main/HISTORY.rst)).
  We do not know whether it changes mutant counts, scores, or the pytest 9.2 fix: the pin stays at 3.8.1 until a deliberate upgrade compares the two on `_core/` (research priority: medium).
- We have not measured how well the mutants of `mutmut` stand in for the faults that matter to provsnap: a wrong canonical byte, a wrong Merkle root, a wrong license verdict.
  Just and colleagues found a correlation on other programs and noted inherent limits ([Just et al., 2014](https://homes.cs.washington.edu/~mernst/pubs/mutation-effectiveness-fse2014-abstract.html)).
  Seeding hand-written faults of those kinds into `_core/` and checking that the known-answer vectors and the mutation-hardened tests catch them would tell us (research priority: high).
- The 85% floor and the four-module list are judgments, not measurements.
  The first baseline will show the actual score, and the first few milestones will show how the ratchet moves; we would revisit both after the first baseline (research priority: medium).
- `mutmut` does not mutate class bodies, so `ConfigDict` settings rely on explicit tests.
  An occasional advisory run of `pytest-gremlins` on the models, which mutated `strict=True` and `frozen=True` in our probe, would check those tests (research priority: low).
- Google's system shows that surfacing survivors in code review is used at scale, by 6,000 engineers ([State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/)).
  We have not tried attaching the survivors of a run to the review package of each milestone; a trial at the first milestone that touches `_core/` would show whether it helps (research priority: low).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the toolchain, including the PyPI exception for `mutmut`.
- [ADR 0040](0040-one-configuration-file-per-tool.md): `.coveragerc.toml` and the `mutmut` settings in `setup.cfg`.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core that both floors and mutation testing target.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the `pydantic` model settings that need explicit tests.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification and known-answer vectors that decide correct behavior.
- [ADR 0045](0045-test-guards.md): the derandomized Hypothesis profile of the regular gate.
- [ADR 0029](0029-determinism-scope.md): why a hash seed can change what a run does.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gate that runs `cov`, and the launcher that records each run's hash seed.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the milestones at which the mutation gate runs.

## References

1. [State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/).
   Goran Petrović, Marko Ivanković, ICSE-SEIP 2018.
   Accessed 2026-11-28.
2. [Branch coverage measurement | Coverage.py](https://coverage.readthedocs.io/en/latest/branch.html).
   Ned Batchelder, latest documentation.
   Accessed 2026-11-28.
3. [FAQ | Coverage.py](https://coverage.readthedocs.io/en/latest/faq.html).
   Ned Batchelder, latest documentation.
   Accessed 2026-11-28.
4. [Coverage is not strongly correlated with test suite effectiveness (The Morning Paper)](https://blog.acolyer.org/2014/10/21/coverage-is-not-strongly-correlated-with-test-suite-effectiveness/).
   Adrian Colyer, 2014-10-21, quoting Laura Inozemtseva and Reid Holmes, ICSE 2014, pp.
   435-445.
   Accessed 2026-11-28.
5. [Are mutants a valid substitute for real faults in software testing?](https://homes.cs.washington.edu/~mernst/pubs/mutation-effectiveness-fse2014-abstract.html).
   René Just, Darioush Jalali, Laura Inozemtseva, Michael D.
   Ernst, Reid Holmes, Gordon Fraser, FSE 2014, pp.
   654-665.
   Accessed 2026-11-28.
6. [mutmut documentation](https://mutmut.readthedocs.io/en/latest/).
   Anders Hovmöller, latest documentation.
   Accessed 2026-11-28.
7. [mutmut on conda-forge (anaconda.org API)](https://api.anaconda.org/package/conda-forge/mutmut).
   Anaconda, Inc., latest version 3.8.0.
   Accessed 2026-11-28.
8. [cosmic-ray on conda-forge (anaconda.org API lookup)](https://api.anaconda.org/package/conda-forge/cosmic-ray).
   Anaconda, Inc., not found.
   Accessed 2026-11-28.
9. [Cosmic Ray documentation](https://cosmic-ray.readthedocs.io/en/latest/).
   Sixty North AS.
   Accessed 2026-11-28.
10. [cosmic-ray on PyPI](https://pypi.org/project/cosmic-ray/).
    Sixty North AS, version 8.9.0 (2026-11-10).
    Accessed 2026-11-28.
11. [cosmic-ray metadata (PyPI JSON API)](https://pypi.org/pypi/cosmic-ray/json).
    PyPI, version 8.9.0.
    Accessed 2026-11-28.
12. [pytest-gremlins on conda-forge (anaconda.org API lookup)](https://api.anaconda.org/package/conda-forge/pytest-gremlins).
    Anaconda, Inc., not found.
    Accessed 2026-11-28.
13. [pytest-gremlins on PyPI](https://pypi.org/project/pytest-gremlins/).
    Mike Lane, version 1.15.0 (2026-11-26).
    Accessed 2026-11-28.
14. [mutmut HISTORY.rst](https://github.com/boxed/mutmut/blob/main/HISTORY.rst).
    Anders Hovmöller, main branch.
    Accessed 2026-11-28.
15. [API Reference | Hypothesis](https://hypothesis.readthedocs.io/en/latest/reference/api.html).
    Hypothesis project, latest documentation.
    Accessed 2026-11-28.
16. [Configuration reference | Coverage.py](https://coverage.readthedocs.io/en/latest/config.html).
    Ned Batchelder, latest documentation.
    Accessed 2026-11-28.
17. [mutmut on PyPI](https://pypi.org/project/mutmut/).
    Anders Hovmöller, version 3.9.0 (2026-11-28).
    Accessed 2026-11-28.
