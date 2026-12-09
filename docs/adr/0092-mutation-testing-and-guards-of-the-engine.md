# ADR 0092: Mutation Testing Covers the Engine's New Core Modules, and the Guards Add Layering Rules for the Public Packages and One Mode for Every Parquet Read

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

The pure-core modules that the engine milestone, M3a, adds fall under the mutation run of [ADR 0044](0044-coverage-floors-and-mutation-testing.md), with its floor of 85%, and their tests open no file.
The store's path rules keep the zero-survivor gate of [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md) as they gain the paths of the tables and the retrieval manifest and three new kinds of temporary file.
Every other module of the mutation run keeps its own gate.
The layering guard of [ADR 0045](0045-test-guards.md) gains five rules.
They keep `provsnap.sources` and `provsnap.testing` free of the network, the store, the engine, and the command-line tool, and keep the network and the store free of the layers above them.
They also keep `import provsnap` light, and the tables' independent witness free of provsnap.
A new guard allows one mode for every Parquet read in the product and the tests, with Arrow's threads and pre-buffering off and page checksums verified.
The fixture-license guard covers the fixture's data inside the package.
The coverage floors, the mutation scope and its gates, and the existing guards' reach transcribe decisions we have made.
The five layering rules, the Parquet-read guard, the fixture-license guard's new reach, and the rule that the new core tests open no file are proposed.
They are not yet approved, and we approve or change them with the engine milestone's batch of records.
We chose this because third parties import `provsnap.sources` and `provsnap.testing`, so one wrong import there would load the network or the store into a plugin.
And in our probes, Parquet reads with Arrow's threads from memory that Python owns aborted or hung processes at exit.

## Context and Problem Statement

[ADR 0044](0044-coverage-floors-and-mutation-testing.md) set the coverage floors, 95% of branches on `src/provsnap/_core/` and 90% on the whole package, and mutation testing over `_core/`.
Its gate is zero unexplained survivors in the canonicalization, licensing, dates, and diff modules, and a score of at least 85% elsewhere in `_core/`, raised as the score improves.
[ADR 0067](0067-mutation-testing-of-the-politeness-modules.md) added the network edge's rate limiter, retry rules, and URL rules, with zero unexplained survivors.
[ADR 0083](0083-mutation-testing-and-guards-of-the-store.md) added the store's path rules and the selection rule of `gc`, with zero unexplained survivors and tests that open no file.
[ADR 0045](0045-test-guards.md) checks each structural claim with a guard that has self-tests, among them the layering guard, the purity guard, and the fixture-license guard.

The engine milestone adds pure logic to the core.
It adds the adapter protocol's value types and the checks of an adapter's declarations ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)), and the planner's checks of ceilings and repeated URLs ([ADR 0089](0089-a-run-of-the-engine.md)).
It also adds the accounting of requested IDs, the retrieval manifest's rows and reader ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)), the assembly of a lock, and the normalization of a source by its adapter's selection rule.
A quiet fault in any of them gives a wrong lock or lets a plan past its ceiling, and a functional test that uses valid inputs would still pass.
The store's path rules gain the tables' directory, the retrieval manifest's name, and the temporary kinds `table`, `run`, and `manifest`.
And the URL rules of the network edge gain the raising of the new code for a proxy variable that cannot be used ([ADR 0089](0089-a-run-of-the-engine.md)).

The milestone also adds four modules that people outside the engine import.
`provsnap.sources` holds the adapter base that every plugin imports, and [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) has an adapter never talk HTTP itself.
`provsnap.testing` holds the contract suite that a third party runs on its adapter without a store.
`provsnap.aio` and the root module `provsnap/__init__.py` hold the public API, and every import of any provsnap module runs the root module first ([ADR 0090](0090-command-line-interface-and-python-api.md)).
The layering guard follows import chains through provsnap's own modules for the core's rules.
The module of the ports, which `sources` and `testing` need for the protocol's types, imports the network edge, so a rule that followed chains would refuse an import that brings in only types.
A new independent witness, `tests/tablecheck/`, reads the store's tables and exports them for the blind verifier, written without reading the store's table code ([ADR 0086](0086-record-set-tables.md)); like the store's checker, it can witness only if it shares no code with what it checks.

Parquet reads raised a fault of their own.
In our probes of 2026-12-07, child processes read a Parquet file with `pq.read_table` from an `io.BytesIO`, with Arrow's defaults.
Some ended after their last line with `SIGABRT` on Python 3.12, and some never exited on Python 3.15.
Of 20 processes, 11, 9, and 13 failed on Python 3.12, on Python 3.15, and in the environment of our lowest supported dependency versions.
Reading from a file object with pre-buffering off but Arrow's threads on, 3 and 8 of 20 still failed on Python 3.12 and Python 3.15.
With both off, none of 150 runs failed in either of two forms, `pq.read_table` on a file object and `ParquetFile` read through `iter_batches`.
Each form ran 60 times on Python 3.12, 60 on Python 3.15, and 30 in the environment of our lowest versions.
A half-second sleep before exit hid the fault, which suggests a race at the interpreter's finalization, but we did not find its cause.
PyArrow's defaults are the ones that failed: `pre_buffer` is `True`, in which case "Arrow will use a background I/O thread pool", and `use_threads` is `True`, to "Perform multi-threaded column reads" ([PyArrow, `read_table`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.read_table.html)); `ParquetFile` has the same defaults, and `page_checksum_verification` is `False` unless set ([PyArrow, `ParquetFile`](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.ParquetFile.html)).
[ADR 0086](0086-record-set-tables.md) therefore reads every table in one mode: a `ParquetFile` built with `pre_buffer=False` and `page_checksum_verification=True`, read through `iter_batches` with `use_threads=False`.
A fault that appears at random at the end of a test run would fail the gate at random, so the tests must read in that mode too.
Ruff's banned-API rule could flag some of these calls, but our `ruff.toml` applies it to the pure core only ([ADR 0045](0045-test-guards.md)).

Finally, the fixture adapter's data ship inside the package, under `src/provsnap/sources/fixture/data/` ([ADR 0085](0085-fixture-adapter.md)), while the fixture-license guard reads only `tests/`, and [ADR 0006](0006-data-is-never-apache-licensed.md) forbids Apache-2.0 for data.

So the question this record answers is which of the engine's modules the mutation run covers, by which gate, and which rules the guards gain for the engine's packages, its Parquet reads, and its shipped data.

## Decision Drivers

- The tests notice a wrong ceiling, a dropped missing ID, or a wrong lock in the core's new logic, not only run it.
- The paths that guard the store keep zero unexplained survivors as they grow.
- Mutation verdicts stay repeatable: the tests of mutated modules open no file.
- What a plugin or a third party imports from provsnap never loads the network, the store, the engine, or the command-line tool.
- `import provsnap` stays light, checked by a guard over the source as well as by a test in one process.
- Every Parquet read in the product and the tests uses the one mode that never failed at exit, and a new read cannot quietly use another.
- Every data file ships under a data license, wherever it lives in the repository.
- One guard framework holds every rule, each rule with a self-test.

## Prior Art and Market

Mutation tools let a project choose what it mutates, and some fail a build on a score.

- **`mutmut`**, our tool, "mutates all python files in source_paths" by default, narrows that with `only_mutate`, selects tests with `pytest_add_cli_args_test_selection`, and skips a line marked `# pragma: no mutate`; it points to mutmut 2 "If you want to mutate code outside of functions" ([mutmut documentation](https://mutmut.readthedocs.io/en/latest/)).
- **Stryker**, for JavaScript: "With `mutate` you configure the subset of files or just one specific file to be mutated", and below the `break` threshold "Stryker will exit with exit code 1, indicating a build failure" ([Stryker configuration](https://stryker-mutator.io/docs/stryker-js/configuration/)).
- **`cargo-mutants`**, for Rust: `--file` will "Mutate only functions in files matching the glob" ([cargo-mutants, filtering files](https://mutants.rs/skip_files.html)).

Import rules and call rules have tools of their own.

- **Import Linter:** "Forbidden contracts check that one set of modules is not imported by another set of modules".
  With `allow_indirect_imports` set to `True`, it will "allow indirect imports to forbidden modules without interpreting them as a reason to mark the contract broken" ([Import Linter, forbidden contracts](https://import-linter.readthedocs.io/en/stable/contract_types/forbidden/)).
- **Ruff's `banned-api` rule** "Checks for banned imports", configured through `lint.flake8-tidy-imports.banned-api` ([Ruff, `banned-api`](https://docs.astral.sh/ruff/rules/banned-api/)); the page we read says nothing of checking a call's arguments.
- **Semgrep** matches calls by their arguments: "The pattern `requests.get(..., verify=False, ...)` finds calls where an argument appears anywhere" ([Semgrep, pattern syntax](https://docs.semgrep.dev/writing-rules/pattern-syntax)).

| Tool | What it checks | How a rule is stated |
| --- | --- | --- |
| `mutmut`, Stryker, `cargo-mutants` | Whether tests notice a changed line | Globs of files to mutate |
| Import Linter | Imports between modules | Contracts, with indirect imports allowed or not |
| Ruff `banned-api` | Banned imports and names | A list of names, per project |
| Semgrep | Calls, by name and arguments | Patterns over code |
| Provsnap | Mutants in the core, three network modules, and two store modules; imports; Parquet calls and their keywords | Globs in `setup.cfg`; guard modules that parse the source, each with self-tests |

Our new layering rules count direct imports only, as Import Linter does with `allow_indirect_imports`, and our Parquet-read guard matches a call's keywords as a Semgrep pattern does, inside the guard framework that [ADR 0045](0045-test-guards.md) chose over a second tool.
The people who care are plugin authors, whose packages import `provsnap.sources` and `provsnap.testing`; users whose locks rest on the core's logic; and anyone who runs the test suite and needs it to pass or fail for a reason.

## Considered Options

1. The new core modules under the 85% floor, with tests that open no file; five new layering rules over direct imports; a Parquet-read guard of our own; the fixture-license guard over the package's data (chosen).
2. The new core modules under the zero-survivor gate.
3. The new layering rules followed through import chains.
4. Ruff's banned-API list, widened beyond the core, for the Parquet rule.
5. A second tool, Semgrep or Import Linter, for the new rules.
6. No guard for the Parquet mode, left to review.

## Decision Outcome

We chose option 1.
The new core modules are ordinary core logic, outside the four modules whose survivors [ADR 0044](0044-coverage-floors-and-mutation-testing.md) reviews one by one.
So the floor of 85% applies to them as to the rest of the core, and their pure tests keep the run repeatable.
The path rules stay under zero survivors, because their new paths are where a wrong rule would write outside the store, the reason that [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md) gives.
Counting direct imports lets `sources` and `testing` import the ports' types while no module of theirs imports the network, the store, or the engine itself.
A guard of our own states the Parquet mode as rules over calls and their keywords, over the product and the tests.
Ruff's list cannot do that in our configuration, and the guard lives with the other guards and their self-tests.

### Rules

#### Rules We Have Decided

- **Coverage:** branch coverage with floors of 95% on `src/provsnap/_core/` and 90% on the whole package, enforced on Python 3.12 by the `cov` task ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)).
- **Mutation of the core:** the mutation run mutates `src/provsnap/_core/`, so every new core module falls under it.
  Outside the canonicalization, licensing, dates, and diff modules, the gate is a score of at least 85%, raised as the score improves, and those four keep zero unexplained survivors ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)).
  The gate runs at every milestone whose changes touch `_core/`.
- **Mutation of the network's modules:** `src/provsnap/_net/limiter.py`, `retry.py`, and `urls.py` (with pure HTTPS URL parsing and redaction in `src/provsnap/_core/urls.py`) keep the gate of zero unexplained survivors ([ADR 0067](0067-mutation-testing-of-the-politeness-modules.md)).
- **Mutation of the store's path rules:** `src/provsnap/_store/layout.py` and the selection rule of `src/provsnap/_store/gc.py` keep the gate of zero unexplained survivors, with tests that open no file ([ADR 0083](0083-mutation-testing-and-guards-of-the-store.md)); the engine milestone's new paths and kinds of temporary file in `layout.py` are under it.
- **The existing guards reach the new code:** the pure core imports nothing from `_net`, `_store`, `_engine`, `sources`, `export`, or `cli`, and no network, disk, process, concurrency, clock, or randomness module.
  It never opens a file by its path, only `_net/transport.py` imports an HTTP library, and only `provsnap.cli` imports `typer` ([ADR 0045](0045-test-guards.md), [ADR 0012](0012-typer-with-a-cli-contract-test.md)).
- **Self-tests:** each new guard rule has self-tests that build a violation and show that the guard rejects it ([ADR 0045](0045-test-guards.md)).
- **Data licenses:** data files are never Apache-2.0 ([ADR 0006](0006-data-is-never-apache-licensed.md)), and every fixture under `tests/` other than Python sources and README files is `CC0-1.0` or public domain ([ADR 0045](0045-test-guards.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The new core modules' tests** open no file, and run in the mutation run's selection of tests.
  The milestone's review shows a mutation run on a fresh `mutants/` that holds every module of `only_mutate` in `setup.cfg` to its gate.
  That is the floor for the new core modules, and zero unexplained survivors for the path rules and the network's modules.
- **The layering guard gains five rules:**
    - The pure core imports nothing of `provsnap.testing` or `provsnap.aio`, as it imports nothing of the other layers.
    - `provsnap.sources` imports nothing of `_net`, `_store`, `_engine`, `testing`, or `cli`, and neither `httpx2` nor `sqlite3`; `provsnap.testing` imports nothing of `_net`, `_store`, `_engine`, or `cli`.
      Each rule counts a module's own imports only, not those of the modules it imports, so that importing the ports' module passes.
      Pure HTTPS URL parsing, canonicalization, and redaction live in `provsnap._core.urls`, so `provsnap.testing` and the engine enforce identical URL rules without crossing into `_net`.
    - `_net` and `_store` import nothing of `_engine`, `sources`, `testing`, `cli`, or `aio`.
    - `provsnap/__init__.py` and `provsnap/aio.py` import nothing of provsnap, `pyarrow`, or `typer` at module level outside `if TYPE_CHECKING:` ([ADR 0090](0090-command-line-interface-and-python-api.md)).
    - `tests/tablecheck/` never imports provsnap, directly or through another module of `tests/`, as `tests/storecheck/` does not ([ADR 0083](0083-mutation-testing-and-guards-of-the-store.md)).
- **The Parquet-read guard,** a new module `tests/_guards/parquet.py`, allows only the read mode of [ADR 0086](0086-record-set-tables.md), over `src/` and `tests/`.
  Ruff's banned-API list is not used for it, because `ruff.toml` applies that list to the pure core only, and a ban cannot require a keyword.
  A file's metadata and schema, in the product as in the tests, come from the `metadata` and `schema_arrow` of such a `ParquetFile`.
  Its rules are these:
    - Every call of `ParquetFile` passes `pre_buffer=False` and `page_checksum_verification=True`.
    - A `ParquetFile` is read only through `iter_batches`, and every call of `iter_batches` passes `use_threads=False`.
    - Every other read is refused, in any form: `read_table`, `read_pandas`, `ParquetDataset`, an import of `pyarrow.dataset`, and the `read`, `read_row_group`, `read_row_groups`, and `scan_contents` methods of a `ParquetFile`.
    - `pq.read_metadata` and `pq.read_schema` are refused too, since no probe has shown how they behave at exit.
    - In `src/`, only `_store/tables.py` calls `ParquetFile`.
- **The guard is registered** in the list of guards of `tests/unit/test_conventions.py`, so that it runs over the real tree as the other guards do.
- **The fixture-license guard** treats the files under `src/provsnap/sources/fixture/data/`, apart from a `README.md`, as fixtures, as it treats those under `tests/`.
  `REUSE.toml` annotates the fixture's data and the shipped license registry `CC0-1.0`, the data's `README.md` Apache-2.0, and the recipe and ID file of the milestone's exit test `CC0-1.0`.

### Consequences

- Good: a mutant in the planner, the accounting of IDs, the manifest's reader, or the lock's assembly that no test notices lowers the score below its floor, where a coverage report would show nothing.
- Good: a plugin that imports `provsnap.sources`, and a third party that runs `provsnap.testing`, load no network client, store, engine, or command-line tool, and a guard rather than a reviewer's memory keeps it so.
- Good: `import provsnap` stays free of the engine, `pyarrow`, and `typer`, checked over the source on every run of the gate.
- Good: a new Parquet read, in the product or in a test, that turns Arrow's threads back on or skips the page checksums fails a guard at once, rather than failing the gate at random later.
- Good: the fixture's data cannot ship under the project's code license by mistake.
- Bad: the mutation run grows by the new core modules, by an amount we know only after the first run.
- Bad: counting direct imports lets a module of `sources` reach the network through another provsnap module that imports it; the rule rests on the ports' module importing from the network only what the protocol needs.
- Bad: a test cannot read a table in a shorter way, such as one call of `read_table`, so every reader of a table repeats the one mode.
- Bad: the Parquet-read guard works on syntax, so a read made through `getattr`, an alias of a method stored in a variable, or a dictionary of keywords passed with `**` escapes it, as the other guards' limits state ([ADR 0045](0045-test-guards.md)).
- Neutral: `setup.cfg` needs no new glob for the core, whose glob already covers the new modules; its test selection takes the new core tests.
- Risk: the cause of the fault at exit is unknown, so a future version of PyArrow or CPython could fault in the chosen mode too; the thirty-process read test of [ADR 0086](0086-record-set-tables.md) would show it in the gate.

### Confirmation

The engine milestone's tests and configuration check these rules on `dev`.

- `setup.cfg` lists `src/provsnap/_core/*` (including `_core/urls.py`), the three network modules, `src/provsnap/_store/layout.py`, and `src/provsnap/_store/gc.py` in `only_mutate`, and `tests/unit/core` among its tests.
  The new core modules' tests live under `tests/unit/core`, and the milestone's integration adds any test outside it to the selection.
  The milestone's review package shows a mutation run, with `mutants/` removed first, that holds every module of `only_mutate` to its gate; no test checks the run's scope or its result.
- `tests/_guards/layering.py` holds the five new rules, and its self-tests under `tests/unit/` build a violation of each and show that the guard rejects it, and show that `sources` and `testing` importing the ports' module pass.
- `tests/_guards/parquet.py` holds the Parquet-read guard.
  Its self-tests show that a forbidden call, a missing keyword, a read other than `iter_batches`, and a `ParquetFile` outside `_store/tables.py` each fail it, and that the one mode passes.
- `tests/_guards/fixture_licenses.py` reads the fixture's data under `src/`, with self-tests for a data file annotated Apache-2.0 and one not annotated.
- `tests/unit/test_conventions.py` runs every file-reading guard over the real tree in every test environment, and registers the Parquet-read guard in its list of guards.
- `pixi run --locked cov` checks the coverage floors on Python 3.12.

## Pros and Cons of the Options

### The 85% Floor for the New Core, Direct-Import Rules, and a Parquet Guard of Our Own

The rules above.

- Good, because every new rule is a test in the framework that holds the others.
- Good, because the ports' types reach `sources` and `testing` without an exception to the rules.
- Bad, because counting direct imports leaves a path through other provsnap modules unchecked.

### The New Core Modules Under the Zero-Survivor Gate

Every survivor in the new core modules is killed or explained, as in the four critical modules.

- Good, because no survivor in the planner or the assembly could hide in a score.
- Bad, because [ADR 0044](0044-coverage-floors-and-mutation-testing.md) reserves that gate for the modules whose errors change a hash or a license verdict, and the cost of reviewing each survivor would grow with every core module.

### Rules Followed Through Import Chains

The new rules follow imports through provsnap's own modules, as the core's rules and `net-imports-store` do.

- Good, because no path to the network through another module could escape.
- Bad, because the ports' module imports the network edge for its types, so `sources` and `testing` could not import the protocol at all without an exception to the rule.

### Ruff's Banned-API List for the Parquet Rule

Widen `TID251` beyond the pure core and ban the Parquet calls by name.

- Good, because Ruff already runs in the gate.
- Bad, because the page we read describes a check of banned imports and names, and our rule must require keywords on allowed calls, which a ban cannot state.
- Bad, because widening the list would apply the core's bans on the clock and randomness to the whole package.

### A Second Tool

Semgrep for the call rules, or Import Linter for the import rules.

- Good, because both state such rules directly.
- Bad, because [ADR 0045](0045-test-guards.md) chose one guard framework for every structural claim, and a second tool would split the rules and their self-tests.

### No Guard for the Parquet Mode

Leave the mode to review.

- Good, because it costs no code.
- Bad, because a read in Arrow's defaults fails at exit only some of the time, so a review could miss it and the gate would then fail at random.

## Open Questions and Further Research

- What causes the abort and the hang at exit?
  Reading the sources of Arrow's thread pools and of CPython's finalization, or a minimal reproduction sent to the Arrow project, would tell us whether the chosen mode is safe by design or only by our counts (research priority: medium).
- Should the engine's composition of a run, which opens files and sockets, be split further so that more of it is pure and can be mutated?
  A look at the engine's code once it exists would show what part is pure (research priority: low).
- Should a guard check that the tests of mutated modules open no file, rather than review?
  The purity guard's checks could be applied to those tests; its false positives on test helpers would decide whether it is worth it (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0006](0006-data-is-never-apache-licensed.md): data files are never Apache-2.0.
- [ADR 0012](0012-typer-with-a-cli-contract-test.md): `typer` only in `provsnap.cli`.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the blind verifier, which the tables' witness feeds.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): adapters that never talk HTTP themselves.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): the coverage floors and the mutation run that covers the new core modules.
- [ADR 0045](0045-test-guards.md): the guard framework, which gains these rules.
- [ADR 0067](0067-mutation-testing-of-the-politeness-modules.md): the network's modules under zero survivors, one of which the engine milestone edits.
- [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md): the store's path rules under zero survivors, and the store checker's import rule.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): `provsnap.sources`, `provsnap.testing`, and the protocol's types in the core.
- [ADR 0085](0085-fixture-adapter.md): the fixture's data inside the package.
- [ADR 0086](0086-record-set-tables.md): the one Parquet read mode that the new guard checks, and the tables' witness.
- [ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md): the retrieval manifest, whose reader is a new core module.
- [ADR 0089](0089-a-run-of-the-engine.md): the planner's checks in the core.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the public API loaded on first use.

## References

1. [mutmut documentation](https://mutmut.readthedocs.io/en/latest/).
   The mutmut project, latest documentation.
   Accessed 2026-12-07.
2. [Configuration](https://stryker-mutator.io/docs/stryker-js/configuration/).
   Stryker Mutator, StrykerJS documentation.
   Accessed 2026-12-07.
3. [Filtering files](https://mutants.rs/skip_files.html).
   The cargo-mutants project, cargo-mutants documentation.
   Accessed 2026-12-07.
4. [Forbidden](https://import-linter.readthedocs.io/en/stable/contract_types/forbidden/).
   The Import Linter project, stable documentation.
   Accessed 2026-12-07.
5. [banned-api (TID251)](https://docs.astral.sh/ruff/rules/banned-api/).
   Astral, Ruff documentation.
   Accessed 2026-12-07.
6. [Pattern syntax](https://docs.semgrep.dev/writing-rules/pattern-syntax).
   Semgrep documentation.
   Accessed 2026-12-07.
7. [pyarrow.parquet.read_table](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.read_table.html).
   Apache Arrow project, version 26.0.1.
   Accessed 2026-12-07.
8. [pyarrow.parquet.ParquetFile](https://arrow.apache.org/docs/python/generated/pyarrow.parquet.ParquetFile.html).
   Apache Arrow project, version 26.0.1.
   Accessed 2026-12-07.
