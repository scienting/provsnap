# ADR 0083: Mutation Testing Also Covers the Store's Path Rules and the Selection Rule of `gc`, and the Layering Guard Confines SQLite, File Locks, and the Store Checker

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

The mutation run of [ADR 0044](0044-coverage-floors-and-mutation-testing.md) also mutates the store's path rules, `src/provsnap/_store/layout.py`, and the rule that selects what `gc` removes, in `src/provsnap/_store/gc.py`, with every surviving mutant killed by a test or marked with a reason.
Their tests open no file, so that the mutation run can select them.
The layering guard of [ADR 0045](0045-test-guards.md) also gains four rules.
Only the catalog's module imports `sqlite3`, only the two lock modules and the store's disk seam import `fcntl`, the network edge imports nothing of the store, and the store's independent checker imports nothing of provsnap.
The mutation scope transcribes a decision we have made, and the four guard rules are new rules that this record proposes for approval with the store milestone's review batch.

## Context and Problem Statement

[ADR 0044](0044-coverage-floors-and-mutation-testing.md) set mutation testing for the pure core, with a gate of zero unexplained survivors in four critical modules.
[ADR 0067](0067-mutation-testing-of-the-politeness-modules.md) widened it to three modules of the network edge whose logic decides how fast provsnap may call a provider, when it tries again, and which hosts it may reach.
The reason of both records applies to the store: coverage shows which code the tests run, not whether they would notice that code being wrong.

Two parts of the store milestone, M2b, are plain logic with no input or output of their own, and a quiet fault in either would lose or expose data.

- The path rules turn digests, run IDs, and temporary names into paths below the store's root ([ADR 0078](0078-store-paths-location-and-run-id.md)).
  A rule that accepted one character too many, or built a path one level too high, could let a string from a lock write outside its directory, and every functional test that uses only valid digests would still pass.
- The selection rule decides what `gc` removes ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
  A comparison with the grace period turned the wrong way, or a referenced blob counted as free, would delete a blob that a lock still needs, and the loss would show only when someone tried to rebuild that lock.

The other modules of the store open files, run SQLite, take locks, and start processes, and their tests do too.

The store milestone also brings dependencies that the layering guard of [ADR 0045](0045-test-guards.md) does not yet confine.
That guard already keeps the pure core free of the network, the disk, and the clock, keeps every HTTP library inside `src/provsnap/_net/transport.py`, and keeps the blind verifier and the fault server from importing provsnap.
The store adds three more boundaries that a review could miss.
The catalog is the one place that speaks SQLite, and no SQLite type, exception, or constant is meant to cross the store's ports, as no `httpx2` one crosses `Transport` ([ADR 0032](0032-httpx2-behind-one-transport-module.md)).
File locks, through `fcntl`, belong to the host lock of [ADR 0063](0063-host-lock-in-a-per-user-location.md), the store lock of [ADR 0080](0080-store-lock-gc-and-rebuild.md), and the store's seam for its system calls.
And [ADR 0066](0066-network-events-through-an-injected-sink.md) keeps the network code from depending on the store, which a single import would undo.
The store milestone's design also adds an independent checker of a store directory, `tests/storecheck/`, written without reading the store's code.
It can witness the store only if it shares none of its code, as the blind verifier of [ADR 0016](0016-normative-specification-and-blind-verifier.md) shares none of the core's.

So the question this record answers is which parts of the store the mutation run covers, by which gate, and which import rules the layering guard gains for the store.

## Decision Drivers

- The tests notice a path that leaves its directory, or a removal that `gc` should not make, not only run the code that makes them.
- Every surviving mutant in the code that guards paths and deletions is named and reviewed, not hidden in a percentage.
- Mutation verdicts stay repeatable: no file, no process, no wall clock, and no random draw that a test does not fix.
- A mutation run stays affordable at each milestone.
- Each boundary of the store that a single import could break is checked by a guard, not left to review.
- The store's independent checker shares no code with the store it checks.
- One tool and one configuration serve the core, the network edge, and the store.

## Prior Art and Market

Every mutation tool we read lets a project choose which files it mutates, and most let it fail the build on a threshold.

- **`mutmut`**, our tool, "mutates all python files in source_paths" by default, an `only_mutate` list narrows that to named patterns, and `pytest_add_cli_args_test_selection` selects the tests it runs ([mutmut documentation](https://mutmut.readthedocs.io/en/latest/)).
- **Stryker**, for JavaScript, configures through `mutate` "the subset of files or just one specific file to be mutated", and a `break` threshold below which "Stryker will exit with exit code 1, indicating a build failure" ([Stryker configuration](https://stryker-mutator.io/docs/stryker-js/configuration/)).
- **PIT**, for Java, takes `targetClasses`, "The classes to be mutated", and a `mutationThreshold`, the "Mutation score threshold at which to fail the build" ([PIT Maven quickstart](https://pitest.org/quickstart/maven/)).
- **`cargo-mutants`**, for Rust, takes `--file` to "Mutate only functions in files matching the glob", and suggests exclusions for "modules that are inherently hard to automatically test" ([cargo-mutants, filtering files](https://mutants.rs/skip_files.html)).
  It exits with code 2 when it "Found some mutants that were not covered by tests" ([cargo-mutants, exit codes](https://mutants.rs/exit-codes.html)).
- **Google's mutation system** surfaces surviving mutants in code review rather than as a score ([State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/)).

Import rules have tools of their own.

- **ArchUnit** checks "the architecture of your Java code using any plain Java unit test framework", including dependencies between packages and layers ([ArchUnit](https://www.archunit.org/)).
- **Import Linter** "allows you to impose constraints on the imports between your Python modules", with contract types for forbidden imports, protected modules, layers, and independence ([Import Linter](https://import-linter.readthedocs.io/en/stable/)).
- **Ruff's banned-API rule** bans modules or members project-wide, and "is only meant to flag accidental uses, and can be circumvented via eval or importlib" ([`banned-api` (`TID251`)](https://docs.astral.sh/ruff/rules/banned-api/)).

| Tool | How the scope is chosen | How a breach fails |
| --- | --- | --- |
| `mutmut` | `source_paths` and `only_mutate` patterns | Our review reads its statistics ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)) |
| Stryker, PIT | Globs of files or classes | A score below a threshold fails the build |
| `cargo-mutants` | `--file` globs and exclusions | A missed mutant gives exit code 2 |
| Import Linter, ArchUnit | Contracts between modules or packages | A broken contract fails the check |
| Provsnap | The core, three network modules, and now two store modules; four new import rules | Zero unexplained survivors in the named modules; a failing guard test |

Provsnap follows Google's system in treating each survivor in the modules that matter most as a finding to review, and keeps its own import guard, which [ADR 0045](0045-test-guards.md) chose over Import Linter.
The people who care are users whose locks rest on the blobs in a store, and who would lose them to a wrong removal or expose another directory to a wrong path.

## Considered Options

1. The path rules and the selection rule of `gc` in the mutation run with zero unexplained survivors, and four new rules of the layering guard (chosen).
2. No module of the store in the mutation run.
3. Every module of `src/provsnap/_store/` in the mutation run.
4. The two modules under the ratcheted floor of 85% rather than zero survivors.
5. The four import boundaries left to review, or checked with Import Linter.

## Decision Outcome

We chose option 1.
The path rules and the selection are where a wrong but consistent decision would write outside the store or delete a needed blob, and both are pure, so a mutation run over them is repeatable and its cost bounded.
Zero unexplained survivors puts each surviving mutant in front of a reviewer, as in the core's critical modules and the network's three.
The rest of the store stays under the coverage floors, the fault tests, and the independent checker, because its tests need files, SQLite, and processes, which would make each mutant's verdict slow and hard to repeat.
The four import rules turn boundaries that one line of code could break into failing tests, in the guard that already holds the project's other boundaries.

### Rules

#### Rules We Have Decided

- The mutation run mutates `src/provsnap/_store/layout.py` and the selection rule of `src/provsnap/_store/gc.py`, as well as `src/provsnap/_core/` and the three modules of [ADR 0067](0067-mutation-testing-of-the-politeness-modules.md).
- In those two store modules the gate is zero unexplained survivors: every surviving mutant is killed by a new test or marked `# pragma: no mutate` with a one-line reason.
- In the store milestone's design, the unit tests of the path rules and of the selection rule open no file, so that the mutation run can select them.
- The tool, its version, the fixed Hypothesis profile, and the review of each pragma's reason are those of [ADR 0044](0044-coverage-floors-and-mutation-testing.md).
- This record widens the scope of [ADR 0044](0044-coverage-floors-and-mutation-testing.md) again, as [ADR 0067](0067-mutation-testing-of-the-politeness-modules.md) did, and the other rules of both stand.

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- The layering guard of [ADR 0045](0045-test-guards.md) gains four rules, each with a self-test that builds a violation and shows that the guard rejects it:
    - Only `src/provsnap/_store/catalog.py` imports `sqlite3`.
    - Only `src/provsnap/_net/hostlock.py`, `src/provsnap/_store/disk.py`, and `src/provsnap/_store/lock.py` import `fcntl`.
    - No module of `src/provsnap/_net/` imports anything of `src/provsnap/_store/` at run time ([ADR 0066](0066-network-events-through-an-injected-sink.md)).
    - Nothing under `tests/storecheck/` imports provsnap.

### Consequences

- Good: a path rule that lets a string out of its directory, or a selection that removes a referenced or recent blob, shows up as a survivor that someone must kill or explain.
- Good: keeping the two modules free of files keeps their tests fast and their results the same on every run.
- Good: SQLite, file locks, and the network's independence from the store each have one place, checked by a test rather than by a reviewer's memory.
- Good: the store's independent checker cannot share a mistake with the store, because it cannot import it.
- Bad: the mutation run takes longer, by an amount we cannot know until the modules exist.
- Bad: the two modules must keep their logic apart from the disk, so a change that put a file into either would break the run's selection.
- Bad: the rest of the store, such as the catalog's open, the promotion's order, and the store lock, is checked by coverage, the fault tests, and the independent checker, not by mutation.
- Neutral: `setup.cfg` gains the two modules in `only_mutate` and their tests in the test selection.
- Risk: some mutants of the grace period's comparison may differ only at an instant that no test reaches, and need a pragma; review checks each pragma's reason, as for the core.
- Risk: the layering guard works on syntax and does not see an import made through `exec` ([ADR 0045](0045-test-guards.md)), so the new rules share its limits.

### Confirmation

- The store milestone's tests and configuration check these rules, those proposed for approval among them.
- `setup.cfg` lists `src/provsnap/_store/layout.py` and `src/provsnap/_store/gc.py` in `only_mutate` and their tests, `tests/unit/store/test_layout.py` and `tests/unit/store/test_gc.py`, in `pytest_add_cli_args_test_selection`.
  The milestone's review shows a mutation run, with `mutants/` removed first, with no unexplained survivor in them.
  No test checks the scope of the mutation run or its result; the configuration and the review do.
- `tests/unit/store/test_layout.py` and `tests/unit/store/test_gc.py` build what they test in memory and open no file, but no guard checks that they open none.
- `tests/_guards/layering.py` holds the four new rules, and `tests/unit/test_guard_layering.py` holds their self-tests, which build a violation of each rule and show that the guard rejects it; `tests/unit/test_conventions.py` runs the guard over the real tree in every test environment.
- Review checks each `# pragma: no mutate` in the two modules for its one-line reason; neither module holds one yet.

## Pros and Cons of the Options

### Two Store Modules Under the Strict Gate, and Four Import Rules

The path rules and the selection join the mutation run with zero unexplained survivors, and the guard gains four rules.

- Good, because every survivor in the code that guards paths and deletions is reviewed.
- Good, because the store's boundaries are checked by tests.
- Bad, because the run takes longer, and the two modules must stay free of the disk.

### No Store Module in the Mutation Run

The mutation run keeps the scope of [ADR 0067](0067-mutation-testing-of-the-politeness-modules.md).

- Good, because the run stays as fast as it is.
- Bad, because the path rules and the selection would rest on coverage alone, which shows only what the tests run.

### Every Module of the Store

Every module of `src/provsnap/_store/` joins the mutation run.

- Good, because nothing in the store would rest on coverage alone.
- Bad, because the tests of the catalog, the files, the lock, and the processes open files, run SQLite, and start processes, so each mutant's verdict would be slow and hard to repeat.

### The Two Modules Under the Ratchet

The two modules join the run under the floor of 85%.

- Good, because some survivors could stay unexplained, which costs less review.
- Bad, because a surviving mutant in a path rule or in the grace period's comparison would hide in a score, which is what the strict gate exists to prevent.

### Import Boundaries Left to Review, or Checked by Import Linter

Review would watch the four boundaries, or Import Linter would check them as contracts.

- Good, because review needs no code, and Import Linter has contract types for forbidden imports.
- Bad, because review misses what one line can break.
- Bad, because [ADR 0045](0045-test-guards.md) set Import Linter aside for the project's other import rules, partly because the layering rules would then live apart from the convention tests, so a second tool would split them.

## Open Questions and Further Research

- How long does the mutation run take once the two store modules exist?
  A timing of the first run would tell us whether a run per milestone stays affordable (research priority: medium).
- Could other decisions of the store, such as which partial download a run may resume or which odd files a rebuild skips, be split into pure modules that the mutation run could cover?
  A look at the store's code, once it exists, would show what part of it is pure (research priority: low).
- `mutmut` 3 does not mutate code outside functions, as its documentation implies by pointing to mutmut 2 "to mutate code outside of functions" ([mutmut documentation](https://mutmut.readthedocs.io/en/latest/), [ADR 0044](0044-coverage-floors-and-mutation-testing.md)).
  So the store's numbers, kept at module level, are not mutated.
  In the store milestone's design, the tests read every number from its one place in the product rather than repeating it; whether a separate test should pin the numbers is open (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval, and under which it widens ADR 0044 without editing it.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the blind verifier, which the store's independent checker follows.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): one module for one library, which the `sqlite3` rule repeats for the catalog.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): mutation testing, whose scope this record widens.
- [ADR 0045](0045-test-guards.md): the layering guard, which gains four rules.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the host lock, one of the three users of `fcntl`.
- [ADR 0066](0066-network-events-through-an-injected-sink.md): the network edge's independence from the store, which a guard rule now checks.
- [ADR 0067](0067-mutation-testing-of-the-politeness-modules.md): the earlier widening, for three network modules.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the path rules that the mutation run covers.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the selection rule that the mutation run covers, and the store lock.

## References

1. [mutmut documentation](https://mutmut.readthedocs.io/en/latest/).
   Anders Hovmöller, latest documentation.
   Accessed 2026-11-30.
2. [Configuration](https://stryker-mutator.io/docs/stryker-js/configuration/).
   Stryker Mutator, StrykerJS documentation.
   Accessed 2026-11-30.
3. [Maven quick start](https://pitest.org/quickstart/maven/).
   PIT project.
   Accessed 2026-11-30.
4. [Filtering files](https://mutants.rs/skip_files.html).
   Martin Pool, cargo-mutants documentation.
   Accessed 2026-11-30.
5. [Exit codes](https://mutants.rs/exit-codes.html).
   Martin Pool, cargo-mutants documentation.
   Accessed 2026-11-30.
6. [State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/).
   Goran Petrović, Marko Ivanković, ICSE-SEIP 2018.
   Accessed 2026-11-30.
7. [ArchUnit](https://www.archunit.org/).
   Peter Gafert and the ArchUnit project, v1.5.0.
   Accessed 2026-11-28.
8. [Import Linter](https://import-linter.readthedocs.io/en/stable/).
   David Seddon, version 2.17.
   Accessed 2026-11-28.
9. [banned-api (TID251)](https://docs.astral.sh/ruff/rules/banned-api/).
   Astral, Ruff documentation, Ruff 0.17.6.
   Accessed 2026-11-28.
