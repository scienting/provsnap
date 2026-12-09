# ADR 0067: Mutation Testing Also Covers the Limiter, Retry, and URL Modules, with Every Survivor Explained

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

The mutation run of [ADR 0044](0044-coverage-floors-and-mutation-testing.md), which mutated only the pure core in `src/provsnap/_core/`, also mutates three modules of the network edge: `src/provsnap/_net/limiter.py`, `src/provsnap/_net/retry.py`, and `src/provsnap/_net/urls.py`.
In them, as in the four critical modules of the core, every surviving mutant is killed by a new test or marked `# pragma: no mutate` with a reason.
Their unit and property tests open no socket and start no server, so that the mutation run can select them.
We chose this because these modules decide, in plain logic, how fast provsnap may call a provider, when it tries again, and which hosts it may reach.
A wrong decision there can pass every test that only runs the code.

## Context and Problem Statement

[ADR 0044](0044-coverage-floors-and-mutation-testing.md) set mutation testing for the pure core.
`mutmut` 3.8.1 mutates `src/provsnap/_core/`, one small change at a time, and checks that some test fails on each.
In the canonicalization, licensing, dates, and diff modules, the gate is zero unexplained survivors, where a survivor is a mutant that no test fails on; elsewhere in the core, the score must stay at or above a ratcheted 85%.
A fixed Hypothesis profile keeps each mutant's verdict repeatable.
Today `setup.cfg` limits mutation to `src/provsnap/_core/*`, and selects the tests in `tests/unit/core` and `tests/property`.
That record's reason applies beyond the core: coverage shows which code the tests execute, not whether they would notice that code being wrong.

The network milestone, M2a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)), adds `src/provsnap/_net/`, and three of its modules hold the rules of [ADR 0033](0033-network-politeness.md) and [ADR 0032](0032-httpx2-behind-one-transport-module.md), with the rates of [ADR 0060](0060-pubchem-rate-and-throttling-status.md) and the backoff and `Retry-After` limit of [ADR 0064](0064-politeness-numbers.md), as logic with no input or output of its own.

- `limiter.py` holds the zero-burst Generic Cell Rate Algorithm, which admits each request at the later of now and a stored time and then moves that time on by one emission interval.
  It reads time only through the `Clock` port of [ADR 0008](0008-pure-core-behind-six-ports.md), and in the network milestone's design it also waits through that port, so a fake clock drives it in tests.
- `retry.py` decides which failures are tried again, counts the five attempts, draws full jitter, which the design takes from a random source the caller passes in, and caps `Retry-After`.
- `urls.py` is provsnap's one URL parser: it reads the origin of a URL, matches its host exactly against the declared hosts, refuses user-info, address literals, and non-ASCII hosts, and redacts URLs for the journal and for error text.

A fault in any of them could be consistent and quiet.
An emission interval computed one step short would admit five requests a second where four were meant.
A retry rule that also retried a 400 would repeat a request that the server had refused.
A host check that matched a suffix would let a request reach a host that no adapter declared.
Each run would still finish, and each functional test that does not pin the exact boundary would still pass.
The cost falls on the provider and on our users: PubChem's throttling page says that a client which "continuously exceeds the limit" is blocked, and that "the blocking time only grows" ([PubChem dynamic request throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling)).

URL parsing in particular is easy to get subtly wrong.
Python's own documentation says that `urlsplit()` and `urlparse()` "do not perform validation of inputs" and "may also succeed on some inputs that might not be considered URLs elsewhere" ([Python `urllib.parse`](https://docs.python.org/3/library/urllib.parse.html)).
It recommends that users of these functions whose values have security implications "code defensively".

The other modules of `src/provsnap/_net/`, the transport, the client, the downloads, the body reader, and the host lock, talk to sockets, threads, and files.
Their tests run against the local fault-injection server, and some start several processes.

So the question this record answers is which modules of the network edge the mutation run covers, and by which gate.

## Decision Drivers

- The tests notice a wrong admission time, retry decision, or host verdict, not only execute the code that makes it.
- Every surviving mutant in the code that guards providers and hosts is named and reviewed, not hidden in a percentage.
- Mutation verdicts stay repeatable: no socket, no server, no wall clock, and no random draw that a test does not fix.
- A mutation run stays affordable at each milestone.
- One tool and one configuration serve the core and the network edge.

## Prior Art and Market

Every mutation tool we read lets a project choose which files it mutates, and most let it fail the build on a threshold.

- **`mutmut`**, our tool, "mutates all python files in source_paths" by default, and an `only_mutate` list narrows that to named patterns.
  `pytest_add_cli_args_test_selection` selects the tests it runs, and it "Knows which tests to execute" for each mutant ([mutmut documentation](https://mutmut.readthedocs.io/en/latest/)).
- **Stryker**, for JavaScript, configures through `mutate` "the subset of files or just one specific file to be mutated".
  Its `thresholds` have a `break` value, `null` by default, below which "Stryker will exit with exit code 1, indicating a build failure" ([Stryker configuration](https://stryker-mutator.io/docs/stryker-js/configuration/)).
- **PIT**, for Java, takes `targetClasses`, "The classes to be mutated", as globs, and a `mutationThreshold`, the "Mutation score threshold at which to fail the build" ([PIT Maven quickstart](https://pitest.org/quickstart/maven/)).
- **`cargo-mutants`**, for Rust, takes `--file` to "Mutate only functions in files matching the glob", and its documentation suggests exclusions for "modules that are inherently hard to automatically test" ([cargo-mutants, filtering files](https://mutants.rs/skip_files.html)).
  It exits with code 2 when it "Found some mutants that were not covered by tests" ([cargo-mutants, exit codes](https://mutants.rs/exit-codes.html)).
- **Google's mutation system** surfaces surviving mutants in code review rather than as a score, and omits code that no test covers ([State of Mutation Testing at Google](https://research.google/pubs/state-of-mutation-testing-at-google/)).

| Tool | How the mutated files are chosen | How the gate fails |
| --- | --- | --- |
| `mutmut` | `source_paths` and `only_mutate` patterns | None in our configuration; [ADR 0044](0044-coverage-floors-and-mutation-testing.md) plans a script that reads its exported statistics |
| Stryker | `mutate` globs | A score below `break` exits 1 |
| PIT | `targetClasses` globs | A score below `mutationThreshold` fails the build |
| `cargo-mutants` | `--file`, `examine_globs`, and exclusions | Exit code 2 when any mutant is missed |
| Provsnap | The core, plus the three modules of this record | Zero unexplained survivors in seven named modules; a ratcheted 85% elsewhere in the core |

Provsnap follows Google's system in treating each survivor in the modules that matter most as a finding to review.
The people who care are the providers whose limits provsnap promises to keep, and the users whose access a provider would block if it did not.

## Considered Options

1. The three modules, with zero unexplained survivors (chosen).
2. The core only, as [ADR 0044](0044-coverage-floors-and-mutation-testing.md) set it.
3. The three modules, under the ratcheted 85% floor rather than zero survivors.
4. Every module of `src/provsnap/_net/`.

## Decision Outcome

We chose option 1.
The three modules are where a wrong but consistent decision would breach a provider's limit or the host allowlist.
Their logic can be tested without a socket, so a mutation run over them is repeatable and its cost is bounded.
Zero unexplained survivors puts each surviving mutant in front of a reviewer, as in the core's four critical modules, rather than letting it hide in a score.
The rest of `src/provsnap/_net/` stays under the coverage floors and the fault-server tests, because its tests need servers and processes, which would make each mutant's verdict slow and harder to repeat.

### Rules

- The mutation run mutates `src/provsnap/_net/limiter.py`, `src/provsnap/_net/retry.py`, and `src/provsnap/_net/urls.py`, as well as `src/provsnap/_core/`.
- In those three modules the gate is zero unexplained survivors: every surviving mutant is killed by a new test or marked `# pragma: no mutate` with a one-line reason.
- In the network milestone's design, the unit and property tests of the three modules open no socket and start no server, so that the mutation run can select them.
- This record adds only these three modules to the run.
- The tool, its version, the fixed Hypothesis profile, and the review of each pragma's reason are those of [ADR 0044](0044-coverage-floors-and-mutation-testing.md).
- This record widens the scope of [ADR 0044](0044-coverage-floors-and-mutation-testing.md), whose other rules stand.

### Consequences

- Good: an admission interval, a retry rule, or a host verdict that is wrong in a way the functional tests miss shows up as a survivor that someone must kill or explain.
- Good: keeping the tests of these modules free of sockets and servers also keeps them fast and their results the same on every run.
- Bad: the mutation run takes longer, by an amount we cannot know until the modules exist.
- Bad: the three modules must keep their logic apart from input and output, so that their tests need no server; a change that put a socket or a file into one of them would break the run's selection.
- Bad: the rest of the network edge, such as the client's order of gates, the resume rules of downloads, and the host lock, is checked by coverage and by fault-server tests only.
- Neutral: `setup.cfg` gains the three modules in `only_mutate` and their tests in the test selection.
- Risk: some mutants of timing arithmetic, such as a comparison that differs only at an instant the fake clock never reaches, may be equivalent to the original, and need a pragma.
  Review checks each pragma's reason, as for the core.
- Risk: a mutant that makes the limiter wait forever hangs its test run, which `mutmut` counts as a timeout, and [ADR 0044](0044-coverage-floors-and-mutation-testing.md) counts a timed-out mutant as killed.

### Confirmation

- Nothing checks this record yet: the three modules do not exist on `dev`, and `setup.cfg` still limits mutation to `src/provsnap/_core/*`.
- When the network milestone lands them, `setup.cfg` lists them in `only_mutate` and their tests in `pytest_add_cli_args_test_selection`.
  The review of that milestone then shows a mutation run with no unexplained survivor in the three modules.
- `pixi run --locked -e mutation mutation` runs the tool and exports its statistics; as [ADR 0044](0044-coverage-floors-and-mutation-testing.md) records, no task yet fails on an unexplained survivor, so the review of each milestone reads the statistics.
- Review checks each `# pragma: no mutate` in the three modules for its one-line reason.

## Pros and Cons of the Options

### The Three Modules, with Zero Unexplained Survivors

The limiter, the retry rules, and the URL parser join the mutation run under the strict gate.

- Good, because every survivor in the code that guards providers and hosts is reviewed.
- Good, because the modules' tests need no server, so the run stays repeatable.
- Bad, because the run takes longer, and the three modules must stay free of input and output.

### The Core Only

The mutation run keeps the scope of [ADR 0044](0044-coverage-floors-and-mutation-testing.md).

- Good, because the run stays as fast as it is.
- Bad, because the limiter, the retry rules, and the URL parser would rest on coverage alone, which shows only what the tests execute.

### The Three Modules, Under the Ratchet

The three modules join the run, held to the 85% floor of the rest of the core.

- Good, because some survivors could stay unexplained, which costs less review.
- Bad, because a surviving mutant in the host check or the admission interval would hide in a score, which is what the strict gate exists to prevent.

### Every Module of the Network Edge

Every module of `src/provsnap/_net/` joins the mutation run.

- Good, because nothing in the network edge would rest on coverage alone.
- Bad, because the tests of the transport, the client, the downloads, and the host lock start servers and processes, so each mutant's verdict would be slow and harder to repeat.

## Open Questions and Further Research

- Does the mutation run cover the three modules at every milestone that changes them, as [ADR 0044](0044-coverage-floors-and-mutation-testing.md) runs it at every milestone that changes the core?
  No record says so yet; the first run comes with the network milestone (research priority: low).
- How long does the run take once the three modules exist?
  A timing of the first run would tell us whether a run per milestone stays affordable (research priority: medium).
- Could the decisions inside the client, such as the order of its gates and its handling of redirect hops, be split into a module with no input or output, so that they too could join the run?
  A look at the client's code, once it exists, would show what part of it is pure (research priority: low).
- Should other pure modules outside the core join the run, such as the conversion of an error group of [ADR 0070](0070-one-order-for-every-error-family.md)?
  This record adds only the three modules, and a later record would add others (research priority: low).
- `mutmut` 3 does not mutate code outside functions, so the numbers in the host policies, which are data at module level, are not mutated.
  The tests read every number from the policy rather than repeating it; whether a separate test should pin the published numbers is open (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record widens the scope of ADR 0044 without editing it.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Clock` port, through which these modules read time; waiting through it and the injected random source are the network milestone's design.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the host allowlist that the URL parser enforces.
- [ADR 0033](0033-network-politeness.md): the limiter and the retry rules that two of the three modules implement.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): mutation testing, whose scope this record widens.
- [ADR 0045](0045-test-guards.md): the network guard, which keeps tests on loopback, and the derandomized Hypothesis profile.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the network milestone, M2a, which brings the three modules.
- [ADR 0060](0060-pubchem-rate-and-throttling-status.md): PubChem's rates, which the limiter holds.
- [ADR 0064](0064-politeness-numbers.md): the backoff and the `Retry-After` limit, which the retry module holds.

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
7. [`urllib.parse`: Parse URLs into components](https://docs.python.org/3/library/urllib.parse.html), section "URL parsing security".
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
8. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling).
   PubChem, NCBI, last updated 2026-08-19.
   Accessed 2026-11-30.
