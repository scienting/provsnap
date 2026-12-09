# ADR 0045: The Test Suite's Guards

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

We check each structural claim of provsnap's design with a guard: a module in `tests/_guards/` that states its rules and its limits and proves with self-tests that it rejects a deliberate violation.
Every guard runs in `pixi run check`, the file-reading guards over the real tree in every test environment and the others in the pytest sessions or the tasks they guard.
The guards that read source code parse it and never import it, so they see every module, including one that would fail to import.
We write these guards ourselves rather than adopting `import-linter` for the layering rules, so that layering, purity, the network guard, the gate's settings, and the fixture-license policy are checked in one place, beside the existing convention tests.
A reviewer would find the first violation of a claim without the guards, if anyone did; with them, the violation fails a test.

## Context and Problem Statement

The design of provsnap makes structural claims that Python itself does not enforce:

- The pure core does no network, disk, or clock access ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- Only one module imports the HTTP library ([ADR 0032](0032-httpx2-behind-one-transport-module.md)), and only the CLI imports `typer` ([ADR 0012](0012-typer-with-a-cli-contract-test.md)).
- No test in the gate reaches the network, and none depends on chance ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
- Committed test data can be redistributed ([ADR 0006](0006-data-is-never-apache-licensed.md)).
- The independent verifier shares no code with provsnap ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).

Python has no enforced module visibility: any module may import any other, and any function may open a file, read the clock, or open a socket.
Review alone would check these claims if they stayed conventions.
A diff shows the lines that a change adds, not the import chain that a new helper module brings into the pure core, nor where a test fixture's content came from.

Two of the claims, on the network and on chance, protect the gate's verdict itself against flaky tests (tests that pass and fail on the same code), which are common and costly.
[Luo et al. (2014)](https://mir.cs.illinois.edu/marinov/publications/LuoETAL14FlakyTestsAnalysis.pdf) studied 201 commits that likely fix flaky tests in 51 open-source projects, and they name network access, the system time, and randomness among the causes.
They also found that "Most flaky tests (78%) are flaky the first time they are written."
A post on the Google Testing Blog reports that, at Google, [about 1.5% of all test runs reported a flaky result in 2016](https://testing.googleblog.com/2016/05/flaky-tests-at-google-and-how-we.html), and that "about 84% of the transitions we observe from pass to fail involve a flaky test".
The Luo et al. finding suggests that a guard should act when a test is written, not when it first fails.

The fixture claim concerns a licensing risk.
Real provider data carries the provider's terms, and those terms vary from source to source, even within one record.
The [PubChem PUG-View record for aspirin (CID 2244)](https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/2244/JSON), retrieved on 2026-11-28, cites sources under CC BY-NC 4.0, CC BY-NC-ND 3.0, CC BY-NC-ND 4.0, and "All rights reserved", beside others under CC0.
A recorded response committed to our repository would appear to be offered under terms its owners never granted.

## Decision Drivers

- A structural claim that we state in a record must fail a test when it is broken.
- The verdict of the tests must not depend on the network, a random seed, or the date.
- A guard must see every module, including one that fails to import.
- A guard must prove that it can fail, so a pass is not vacuous.
- Each guard must state what it cannot see.
- The guards must add no dependency that the gate does not already need.
- The rules must follow import chains through provsnap's own modules, not stop at the first file.

## Prior Art and Market

Testing an architectural claim has a name.
Thoughtworks' Technology Radar describes an [architectural fitness function](https://www.thoughtworks.com/radar/techniques/architectural-fitness-function), "as defined in Building Evolutionary Architectures", as "an objective integrity assessment of some architectural characteristics", which may be built from "unit testing, metrics, monitors, and so on".
Our guards are fitness functions written as ordinary pytest tests.
Existing tools cover five of the concerns that our guards check, taken in turn below: layering, banned calls, the network, randomness, and fixture licenses.

For layering in Java, [ArchUnit](https://www.archunit.org/) checks "the architecture of your Java code using any plain Java unit test framework", covering dependencies between packages and classes, layers, and cycles, by "analyzing given Java bytecode".
In Python, [Import Linter](https://import-linter.readthedocs.io/en/stable/) "allows you to impose constraints on the imports between your Python modules", with built-in contract types for forbidden imports, protected modules, layers, independence, private modules, and acyclic siblings.
Import Linter 2.17 is on [conda-forge](https://github.com/conda-forge/import-linter-feedstock), and its recipe lists `fastapi`, `uvicorn`, `rich`, `click`, and `grimp` as run dependencies, because current releases also ship "a browser-based user interface".
Import Linter is BSD-2-Clause, and its graph comes from [Grimp](https://github.com/python-grimp/grimp), which parses source code (with a Rust parser since Grimp 3.9) rather than importing it.
Grimp still locates a package by "the name of an importable package".

For banned calls, Ruff's [banned-API rule, `TID251`](https://docs.astral.sh/ruff/rules/banned-api/), bans modules or members project-wide, and its documentation says it "is only meant to flag accidental uses, and can be circumvented via eval or importlib".
Ruff's [`DTZ` rules](https://docs.astral.sh/ruff/rules/call-datetime-now-without-tzinfo/) flag naive datetimes, and their recommended fix, `datetime.datetime.now(tz=datetime.timezone.utc)`, still reads the clock.

For the network, [pytest-socket](https://github.com/miketheman/pytest-socket) "Disables all network calls flowing through Python's `socket` interface, including DNS resolution", with allow-lists of hosts, addresses, and CIDR ranges.
Its README warns that socket use in a fixture with a wider scope "won't be disabled during the tests", and its maintainer's [open issue 401](https://github.com/miketheman/pytest-socket/issues/401) says that "the settings are not carried over into the subprocess".
A second tool, [pytest-recording](https://github.com/kiwicom/pytest-recording), offers a `block_network` mark for "`socket`-based transports and `pycurl`", and tests marked for `VCR.py` recording bypass it while recording is on.

For randomness, Hypothesis provides the pieces we use.
Its [`derandomize` setting](https://hypothesis.readthedocs.io/en/latest/reference/api.html) seeds the generator from the test, "so that every run will test the same set of test cases until you update Hypothesis, Python, or the test function".
In its [settings source code](https://github.com/HypothesisWorks/hypothesis/blob/master/hypothesis/src/hypothesis/_settings.py), `derandomize=True` sets `database = None`, and passing a database as well raises an error.
Its built-in `ci` profile is derandomized, with no deadline and no database, and it becomes active by default when the `CI` environment variable is set.
The [settings tutorial](https://hypothesis.readthedocs.io/en/latest/tutorial/settings.html) suggests choosing a profile through an environment variable, which is what our gate does.

For fixture licenses, [Mozilla's license policy](https://www.mozilla.org/en-US/MPL/license-policy/) says that "Trivial bits of Mozilla Code, such as test cases or snippets of code used in documentation, should be put in the public domain", through CC0.
The [web-platform-tests](https://github.com/web-platform-tests/wpt/blob/master/LICENSE.md) suite licenses every contribution under BSD-3-Clause instead.

| Concern | Common tool | What it checks | Where our guard differs |
| --- | --- | --- | --- |
| Layering | Import Linter, ArchUnit (Java) | Import contracts between modules | Also follows chains into helper modules and scans each for disk access and banned calls; never imports |
| Banned calls | Ruff `TID251`, `DTZ` | Banned imports and members; naive datetimes | Ruff stays in use; the guard adds `open`, `pathlib.Path`, `io` beyond buffers, and Unicode-table calls |
| Network | pytest-socket, pytest-recording | In-process `socket` calls | Confines child Python processes and proxy-honoring clients too, and covers doctests |
| Determinism | Hypothesis `ci` profile | Derandomized examples when `CI` is set | The gate requires the `check` profile by its own flag and fails a test whose settings would vary |
| Fixture licenses | Mozilla policy, the [`reuse` tool](https://github.com/fsfe/reuse-tool) | A license per file | Allows only `CC0-1.0` or `LicenseRef-public-domain` under `tests/`, and rejects patterns that reach both fixtures and sources |

Some readers will check a provsnap lock rather than trust it, such as a reviewer, a benchmark organizer, or a company's computational group.
Such a reader relies on the claim that the pure core computes the same snapshot ID from the same inputs.
The guards, with the golden-ID comparison of [ADR 0041](0041-pixi-environments-and-dependency-floors.md), keep that claim true between releases, and their rules are readable in the repository.

## Considered Options

1. Our own guards in `tests/_guards/`, run by the test suite (chosen).
2. Relying on review.
3. Adding the guards in a later milestone.
4. Using `import-linter` for the layering rules.

## Decision Outcome

We chose our own guards.
They meet the drivers within the limits that each guard states: each claim fails a test when broken, each guard proves it can fail, each states its limits, and they use only what the test environments already install.
Review alone fails the first driver, a later milestone fails it for every change made before then, and `import-linter` covers only the layering part of the problem.

### Rules

- Each structural claim is checked by a guard: a module in `tests/_guards/` that states its rules and its limits.
- Each guard has self-tests under `tests/unit/` that build a deliberate violation and show that the guard rejects it.
- The guards that read source code parse it and never import it, so they see every module, including one that would fail to import.
- `tests/unit/test_conventions.py` runs the file-reading guards over the real tree in every test environment, and so in `pixi run check`.
- The guards are these:
    - **Layering:** The pure core imports nothing from `_net`, `_store`, `_engine`, `sources`, `export`, or `cli`, and no network, disk, process, concurrency, clock, or randomness module.
      Only `_net/transport.py` imports an HTTP library, and only `provsnap.cli` imports `typer`.
      The independent verifier in `tests/oracle/` never imports provsnap ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
    - **Purity:** The pure core never calls `open` or another function that opens a file by its path, and never uses `pathlib.Path`.
      From `io` it uses only the in-memory buffers and the abstract types.
    - **Clock and randomness:** Ruff's banned-API list in `ruff.toml`, which applies only inside the pure core, rejects clock and randomness calls there, and Ruff's `DTZ` rules reject naive datetime calls.
    - **Arguments to `anyio`:** No positional arguments are forwarded through the `*args` APIs of `anyio` ([ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md)).
    - **Unicode tables:** The pure core calls nothing whose result depends on the interpreter's Unicode tables ([ADR 0019](0019-unicode-without-normalization.md)).
    - **Network:** Outside the live suite, no test, doctest, or child Python process reaches anything beyond loopback.
    - **Gate:** Under `pixi run check`, every Hypothesis test is derandomized, the live suite never runs, and no test is skipped unless its reason is allowed.
    - **Hash seed:** Every pytest session that a test task starts hashes with a seed that was set before Python started and that the run prints ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
      We decided that in the gate, a session without such a seed stops before collection.
    - **Fixture licenses:** Every file under `tests/` other than Python sources and README files is licensed `CC0-1.0` or `LicenseRef-public-domain` in `REUSE.toml`.
    - **Prose:** No line of a tracked Markdown file holds more than one sentence ([ADR 0049](0049-one-sentence-per-line.md)).
    - **Inline code:** Inline code in tracked Python and Markdown files takes single backticks, never the double backticks of reStructuredText ([ADR 0043](0043-google-style-docstrings.md)).
    - **Docs rendering:** Every page of the built docs has the block structure on the site that CommonMark gives it on GitHub ([ADR 0048](0048-docs-toolchain.md)).
- The layering rules for the pure core apply along import chains through the modules of provsnap itself.
  Each module on such a chain is checked for disk access and banned calls.
- `pytest.toml` loads the network guard into every pytest session with `-p _guards.plugin`.
  The guard then applies to the doctests collected from `src/` as well as to `tests/`.
- Calendar-dependent checks run in a separate `freshness` task, outside the gate.

### Consequences

- Good: each guard turns a sentence we must defend into a failing test.
- Good: the guards share one violation record and one parser (`tests/_guards/syntax.py`), so a new rule costs a module and its self-tests, not a new tool.
- Good: a test checks that the AST guards read every package module, and another that the prose guard reads the repository's Markdown, so a pass is not vacuous.
- Bad: the guards work on syntax, so each has stated limits, such as imports made through `exec` or a method matched by its name alone.
  We fix a false positive by rewriting the code, for example with a lambda.
- Bad: we maintain about 4,800 lines of guard code in `tests/_guards/` and about 3,200 lines of self-tests and convention tests, part of which a library would otherwise maintain for us.
- Risk: most guards pass trivially while `src/` holds little code, and they bind as code arrives.
- Risk: the network guard does not see native extensions that open their own sockets, such as pyarrow's S3 and HTTP filesystems.
  It also misses a child Python started with `-I`, `-E`, or `-S`, and a child program that ignores the proxy variables.
  We would notice such traffic only outside the gate.
- Risk: an interpreter started with `-I` or `-E` ignores the exported hash seed and draws its own, which no log records.
  The golden-ID builds of the `golden-ids` step and the child interpreters that some tests start with `-I` keep that isolation, so a failure in them that depends on hash order cannot be repeated by setting the seed.
- Risk: the gate guard reads a test's Hypothesis settings from an attribute that `@given` stores on the function, which is not public API, so a Hypothesis upgrade could break it; the guard then fails loudly rather than passing.

### Confirmation

- `tests/unit/test_conventions.py` runs the layering, oracle-independence, disk-access, `anyio`-argument, Unicode-table, fixture-license, prose, and inline-code guards over the real tree.
- `tests/unit/test_guard_*.py` hold each guard's self-tests, and `pixi run check` runs them in every test environment.
- `tests/_guards/plugin.py`, loaded by `pytest.toml`, installs the network guard, prints the session's hash seed, and enforces the gate's rule for it; `tests/conftest.py` and `tests/_guards/gate.py` enforce the gate's Hypothesis profile and its skip rules.
- Every pixi task that runs the tests starts pytest or `mutmut` through `tests/_guards/hash_seed.py`, which exports and prints the seed; `tests/unit/test_guard_hash_seed.py` checks the tasks.
- The rendering guard runs in the `docs` task, after the build, and the driver for the Harper grammar checker in `tests/_guards/grammar.py` runs in the `grammar` task ([ADR 0050](0050-grammar-and-spelling-with-harper.md)).
- No `freshness` task is defined in `pixi.toml` yet.

## Pros and Cons of the Options

### Our Own Guards in the Test Suite

Guard modules written for this repository, each with self-tests, run by pytest.

- Good, because one mechanism covers layering, purity, the network, the gate's settings, fixture licenses, and the docs conventions.
- Good, because the guards follow import chains through helper modules and scan each module on the chain for disk access and banned calls.
- Good, because they add no dependency.
- Bad, because we maintain the parser logic and its limits ourselves.
- Neutral, because Ruff's `TID251` and `DTZ` rules stay in use beside them.

### Relying on Review

Write the rules in the records and check them in code review.

- Good, because it costs nothing to set up.
- Bad, because a reviewer, not a tool, would find the first violation, and a diff shows neither an import chain nor where a fixture's content came from.
- Bad, because nothing would show that the gate stays hermetic, that is, independent of the network, chance, and the date.

### Adding the Guards in a Later Milestone

Write the guards once the core holds code.

- Good, because the guards would be written against real modules.
- Bad, because a reviewer would again find the first violation, in code written before the guards existed.

### Using `import-linter` for the Layering Rules

Declare layers and forbidden imports as Import Linter contracts.

- Good, because it is a maintained, documented tool with contract types that match our layering rules.
- Good, because it is on conda-forge, so pixi could install it.
- Bad, because it covers imports only, so purity, the network, the gate, and fixture licenses would still need our own guards, and the layering rules would live apart from the convention tests.
- Bad, because its graph builder needs an importable package name, and its current recipe brings a web stack (`fastapi`, `uvicorn`) into the lint environment.
- Neutral, because its contracts would not scan helper modules for disk access or banned calls along a chain.

## Open Questions and Further Research

- Import Linter 2.17 is on conda-forge, which we did not check before setting it aside.
  Should its contracts run beside our layering guard, as a second opinion, or replace part of it?
  A trial run over the tree at the end of the next milestone, comparing the two verdicts, would answer this (research priority: low).
- The network guard cannot see native code that opens its own sockets.
  An operating-system fence, such as running the test tasks in a network namespace without a route, would close that gap on Linux only, leaving it open on macOS.
  We would need to measure its cost in the gate and decide whether the gap matters once the adapters use pyarrow's filesystems (research priority: medium).
- Hypothesis in derandomized mode tests the same examples "until you update Hypothesis, Python, or the test function", and `pixi.toml` pins Hypothesis only through `pixi.lock`.
  A Hypothesis update in the lock can change the examples the gate draws and expose a failure unrelated to the change under test.
  We should record how often this happens across dependency updates and decide whether to pin Hypothesis exactly (research priority: medium).
- The gate guard depends on a private Hypothesis attribute.
  We should ask upstream whether a public way to read a test's effective settings exists or could be added (research priority: low).
- The fixture-license guard checks the license recorded for each file, not whether the content is in fact synthetic or CC0.
  A provenance note per fixture, or a check that fixtures are generated by committed scripts, would close that gap; we have not measured what it would cost (research priority: low).

## Related Decisions

- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core whose boundaries the layering and purity guards enforce.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the gate whose hermetic verdict the network and gate guards protect.
- [ADR 0006](0006-data-is-never-apache-licensed.md) and [ADR 0047](0047-reuse-and-spdx-headers.md): the data-license rule that the fixture-license guard enforces.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the independent verifier that must never import provsnap.
- [ADR 0019](0019-unicode-without-normalization.md): the rule behind the Unicode-table guard.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the rule behind the `anyio`-argument guard.
- [ADR 0043](0043-google-style-docstrings.md), [ADR 0048](0048-docs-toolchain.md), and [ADR 0049](0049-one-sentence-per-line.md): the docs conventions checked by the inline-code, rendering, and prose guards.

## References

1. [An Empirical Analysis of Flaky Tests](https://mir.cs.illinois.edu/marinov/publications/LuoETAL14FlakyTestsAnalysis.pdf).
   Qingzhou Luo, Farah Hariri, Lamyaa Eloussi, and Darko Marinov, FSE 2014.
   Accessed 2026-11-28.
2. [Flaky Tests at Google and How We Mitigate Them](https://testing.googleblog.com/2016/05/flaky-tests-at-google-and-how-we.html).
   John Micco, Google Testing Blog, May 27, 2016.
   Accessed 2026-11-28.
3. [PUG-View full record for compound 2244 (aspirin), JSON](https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/2244/JSON).
   PubChem, NCBI, response of 2026-11-28.
   Accessed 2026-11-28.
4. [Architectural fitness function](https://www.thoughtworks.com/radar/techniques/architectural-fitness-function).
   Thoughtworks Technology Radar, November 2017.
   Accessed 2026-11-28.
5. [ArchUnit](https://www.archunit.org/).
   Peter Gafert and the ArchUnit project, v1.5.0.
   Accessed 2026-11-28.
6. [Import Linter](https://import-linter.readthedocs.io/en/stable/).
   David Seddon, version 2.17.
   Accessed 2026-11-28.
7. [Grimp](https://github.com/python-grimp/grimp).
   Grimp project, version 3.20.
   Accessed 2026-11-28.
8. [import-linter-feedstock](https://github.com/conda-forge/import-linter-feedstock).
   conda-forge, import-linter 2.17.
   Accessed 2026-11-28.
9. [banned-api (TID251)](https://docs.astral.sh/ruff/rules/banned-api/).
   Astral, Ruff documentation, Ruff 0.17.6.
   Accessed 2026-11-28.
10. [call-datetime-now-without-tzinfo (DTZ005)](https://docs.astral.sh/ruff/rules/call-datetime-now-without-tzinfo/).
    Astral, Ruff documentation, Ruff 0.17.6.
    Accessed 2026-11-28.
11. [pytest-socket](https://github.com/miketheman/pytest-socket).
    Mike Fiedler and contributors, version 0.8.1.
    Accessed 2026-11-28.
12. [Subprocess support (issue 401)](https://github.com/miketheman/pytest-socket/issues/401).
    pytest-socket issue tracker, opened 2025-01-03.
    Accessed 2026-11-28.
13. [pytest-recording](https://github.com/kiwicom/pytest-recording).
    Kiwi.com and contributors, version 0.15.0.
    Accessed 2026-11-28.
14. [API Reference, Hypothesis documentation](https://hypothesis.readthedocs.io/en/latest/reference/api.html).
    Hypothesis developers, version 6.170.23.
    Accessed 2026-11-28.
15. [hypothesis/_settings.py](https://github.com/HypothesisWorks/hypothesis/blob/master/hypothesis/src/hypothesis/_settings.py).
    Hypothesis developers, master branch.
    Accessed 2026-11-28.
16. [Configuring test settings, Hypothesis documentation](https://hypothesis.readthedocs.io/en/latest/tutorial/settings.html).
    Hypothesis developers, version 6.170.23.
    Accessed 2026-11-28.
17. [Mozilla Source Code License Policy](https://www.mozilla.org/en-US/MPL/license-policy/).
    Mozilla, version 4.1.
    Accessed 2026-11-28.
18. [web-platform-tests LICENSE.md](https://github.com/web-platform-tests/wpt/blob/master/LICENSE.md).
    web-platform-tests contributors, master branch.
    Accessed 2026-11-28.
19. [reuse-tool](https://github.com/fsfe/reuse-tool).
    Free Software Foundation Europe, version 6.3.0.
    Accessed 2026-11-28.
