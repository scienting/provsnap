# ADR 0008: A Pure Core Behind Six Ports

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We keep every decision that fixes a hash or a verdict in a pure core, `src/provsnap/_core/`, which does no network, disk, or clock access and draws no random values.
Every effect sits behind one of six typed ports: `Transport`, `BlobStore`, `TableStore`, `Catalog`, `Clock`, and `SourceAdapter`.
Randomness, such as retry jitter, also stays outside the core: it comes from a source the caller passes in.
Two checks in the local gate fail the build when code crosses that boundary: an import-layering test and Ruff's banned-API rule.
The boundary exists because only pure code can be shown by tests to make the snapshot ID depend on its inputs and nothing else.

## Context and Problem Statement

Determinism is provsnap's product claim: a snapshot ID must depend on the recipe, the upstream data it read, and the versions of the transforms it ran, and on nothing else.
The ID must not depend on the time, the machine, the order in which network responses arrive, or a random draw.
Code that reads the clock, the network, or the disk, or draws random values, has inputs that a test cannot see unless they are passed in.
Only pure code, which takes data in and returns data, can be shown by tests to behave that way.

To keep the core pure, our first design put it behind five ports: `Transport`, `BlobStore`, `Catalog`, `Clock`, and `SourceAdapter`.
Working through the store showed two gaps in that list.
First, the tables of normalized records had no port, although a bundle is read as a read-only blob store and carries tables as well.
Second, the jitter in retry backoff had no stated source of randomness, so a retry schedule could not be reproduced in a test.
We closed both gaps with a sixth port, `TableStore`, and an injected random source.

The word "pure" itself had a gap as well.
The first design promised a core with no network, disk, or clock access, while its first guard listed network, clock, and randomness modules and `sqlite3`, and no general filesystem API.
Disk access needed the same guard, with one exception: the pure path classes, which validate a path without touching the filesystem, are needed for checks such as the archive-entry rules.

A rule that lives only in a design document, as the disk rule did, is found broken by a reviewer, if at all.
We wanted each structural claim to be a test that fails.

## Decision Drivers

- The snapshot ID must be shown by tests to depend only on the recipe, the upstream data, and the transform versions.
- Tests of the core must run in memory, with no network, disk, or clock.
- Replacing a library, such as the HTTP client, must change one module and break no test outside it.
- A boundary violation must fail the local gate, not wait for review.
- The enforcement must add no runtime or development dependency we do not already carry.
- A third-party adapter or store must be held to the same behavior as ours.
- The cost in plumbing must stay proportionate to a project of one maintainer.

## Prior Art and Market

Ports and adapters come from Alistair Cockburn's [hexagonal architecture](https://alistair.cockburn.us/hexagonal-architecture/), dated 2005, which states its intent as "Allow an application to equally be driven by users, programs, automated test or batch scripts".
In his terms, "A port identifies a purposeful conversation", and an adapter "converts the API definition to the signals needed by that device".
His testing motive matches ours: "Create your application to work without either a UI or a database so you can run automated regression-tests against the application".
Our six ports are Cockburn's ports, and the modules in `_net/`, `_store/`, and `sources/` are his adapters.

Gary Bernhardt's 2012 screencast [Functional Core, Imperative Shell](https://www.destroyallsoftware.com/screencasts/catalog/functional-core-imperative-shell) describes the inside of Cockburn's hexagon: functions that return values, "surrounded by a shell of imperative code".
He notes that this design "often naturally allows isolated testing with no test doubles".
His talk [Boundaries](https://www.destroyallsoftware.com/talks/boundaries), from SCNA 2012 (Software Craftsmanship North America), argues for simple values "as the boundaries between components and subsystems".
Hexagonal architecture says where effects go, and Bernhardt's pattern adds that the code inside should compute values, not perform actions.
Our core follows both: it receives bytes, records, and times as arguments, and it returns plans, hashes, and verdicts.

The same shape appears in Python's [sans-I/O](https://sans-io.readthedocs.io/) movement, which collects protocol implementations that are "libraries that operate directly on text or bytes", so that one implementation serves "both synchronous and asynchronous I/O code".
The best known is [`h11`](https://h11.readthedocs.io/en/latest/), which describes itself as a "bring-your-own-I/O" library that "contains no I/O code whatsoever".
`httpx2`, the HTTP client we use, sits on `httpcore2`, which uses `h11` for HTTP/1.1, according to the [httpx2 package page](https://pypi.org/project/httpx2/).
The sans-I/O page gives reuse across I/O frameworks as its reason for this shape; we take the same shape for a different reason, testability of a hash.

Several tools enforce layers like ours.
[`import-linter`](https://import-linter.readthedocs.io/en/stable/) "allows you to impose constraints on the imports between your Python modules", with contract types such as forbidden, layers, and independence, checked by its `lint-imports` command.
Ruff's [`banned-api` rule, `TID251`](https://docs.astral.sh/ruff/rules/banned-api/), "Checks for banned imports" and is configured through `lint.flake8-tidy-imports.banned-api`.
Ruff's [`DTZ005`](https://docs.astral.sh/ruff/rules/call-datetime-now-without-tzinfo/) flags `datetime.datetime.now()` without a time zone, because "a naive object does not contain enough information to unambiguously locate itself relative to other datetime objects".
Our ports are typed with `Protocol` classes from [PEP 544](https://peps.python.org/pep-0544/), which gives what it calls "static duck typing", so a type checker checks an implementation's conformance to a port by its structure.
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) sets how third-party adapters conform.

Tests of the core rest on one more choice, fakes over mocks.
Martin Fowler's [Mocks Aren't Stubs](https://martinfowler.com/articles/mocksArentStubs.html) (2007) gives the vocabulary we use for test doubles: "Fake objects actually have working implementations, but usually take some shortcut", while mocks are "objects pre-programmed with expectations".
He notes that tests built on mocks are "more coupled to the implementation of a method", and that changing calls to collaborators usually breaks such a test.
The chapter on [test doubles in Software Engineering at Google](https://abseil.io/resources/swe-book/html/ch13.html) states the preference we follow: "A fake is preferred over other test double techniques because it behaves similarly to the real implementation".
The same chapter names the risk of that choice: "A fake must have its own tests to ensure that it conforms to the API of its corresponding real implementation".
It recommends doing so by "running those tests against both the real implementation and the fake".
The shared contract suites that our Rules require follow that practice; they do not exist yet (see Confirmation).

| Approach | Where effects live | How the boundary is kept | How the core is tested |
| --- | --- | --- | --- |
| Hexagonal architecture | Adapters behind ports | Design discipline | Automated tests drive a port |
| Functional core, imperative shell | The shell | Design discipline | Plain values, no test doubles |
| Sans-I/O (`h11`) | The caller | The library contains no I/O code | Bytes in, events out |
| import-linter | Any | Import contracts in a configuration file | Not covered |
| provsnap | Six ports, typed with `Protocol` | An abstract syntax tree (AST) layering test and Ruff `TID251`, in the gate | In-memory fakes, with contract suites run against fakes and real implementations |

We expect the people who rely on this boundary to be those who buy or audit a verification: a company checking that a training set and a test set do not overlap, or a reviewer reproducing a benchmark.
For them the claim "the ID depends only on its inputs" is the product, and a core with no clock, network, or disk is a small, reviewable body of code that carries it.
Among comparable tools, general data-versioning tools pin data by revision: DVC (Data Version Control) reads a file at a git revision through [`dvc.api.open`](https://doc.dvc.org/api-reference/open), and Hugging Face datasets reads at a commit or tag through [`load_dataset`](https://huggingface.co/docs/datasets/package_reference/loading_methods).
We have not surveyed whether either isolates its hashing from I/O, so we make no claim that their designs differ; we claim only that ours is checked by a test.

## Considered Options

1. A pure core behind six ports, enforced by an AST test and Ruff's banned-API rule, tested with fakes (chosen).
2. Layering by convention and review.
3. Five ports, without `TableStore`.
4. Mocking libraries in tests, such as patching the HTTP client.
5. `import-linter` for the layering rules.

## Decision Outcome

We chose option 1.
It turns the determinism claim into failing tests.
The guards stop the core from reaching the clock, the network, or the disk through any import or call written literally, so a test that feeds it fixed inputs sees all its inputs.
Library choices stay local, because no test patches a library.
The guard adds no dependency: the layering test is built on the standard library's `ast` module, beside the anyio argument check of [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md).
The cost is plumbing, which we accept.

### Rules

- `src/provsnap/_core/` holds the pure core: canonical JSON and hashing, license folding, fetch planning, date logic, and diffing.
  It does no network, disk, or clock access, and it draws no random values.
- Every effect sits behind one of six ports, typed `Protocol` classes in the private module `provsnap._ports`:
    - `Transport`: HTTP requests and streamed responses.
    - `BlobStore`: raw files, each stored once under its content hash.
    - `TableStore`: the tables of normalized records.
    - `Catalog`: the index of blobs, record sets, and snapshots.
    - `Clock`: the current time.
    - `SourceAdapter`: one upstream source, such as the RCSB Protein Data Bank (PDB), with its releases, its fetch plans, and the normalization of its raw files into records.
- Randomness, such as the jitter in retry backoff, comes from a random source that the caller passes in, so that a test can fix it.
- Two checks in the local gate enforce the boundary:
    - An import-layering test walks the syntax tree of `src/provsnap/` and fails if `_core/` imports anything from `_net`, `_store`, `_engine`, `sources`, `export`, or `cli`, or imports `socket`, `sqlite3`, `time`, `random`, `httpx2`, or `anyio`.
      The same test allows `httpx2` only in `_net/transport.py` and `typer` only in `cli/`.
    - Ruff's banned-API rule, `TID251`, rejects clock, randomness, and socket APIs in `_core/`, including `time`, `datetime.datetime.now`, `datetime.date.today`, `random`, `secrets`, `uuid.uuid4`, `os.urandom`, and `socket`.
      Ruff's `DTZ` rules, enabled everywhere, flag calls that create timezone-naive datetimes, such as `datetime.datetime.now()` without a time zone.
- The pure-core guard also bans disk access.
  `_core/` may not import `os`, `shutil`, `tempfile`, `glob`, `sqlite3`, or `io`, except `io.BytesIO`, `io.StringIO`, and the `io` type names.
  It may not call the `open` builtin or use `pathlib.Path`, whose methods do I/O on the filesystem.
  The pure `pathlib.PurePath` family stays allowed for path validation, such as the archive-entry checks.
- The network guard, which refuses non-loopback sockets in every test suite except `tests/live/`, is registered as a pytest plugin through `addopts` (`-p`), so it applies to doctests collected from `src/` as well as to `tests/` ([ADR 0045](0045-test-guards.md)).
- The engine is tested against in-memory fakes of the ports.
  No test mocks a library that provsnap calls, the HTTP library included.
  The network guard's fence around `socket` is no mock: it refuses non-loopback sockets and simulates no result ([ADR 0045](0045-test-guards.md)).
- Every `SourceAdapter` and every `BlobStore` passes one shared contract suite, and the `Transport` suite runs against both its fake and the real HTTP transport.

### Consequences

- Good: every test of the core runs in memory.
  The engine is tested against in-memory fakes of the ports, not against mocks of a library, so replacing a library breaks no test outside the module that wraps it.
- Good: swapping the HTTP library, or adding a store backend such as object storage, changes one module behind one port.
- Good: an independent reader of the core, such as the blind verifier of [ADR 0016](0016-normative-specification-and-blind-verifier.md) or an auditor, has a bounded set of modules to read.
- Bad: the boundary costs plumbing.
  Time, randomness, and I/O are passed in explicitly, which lengthens signatures.
  That is the price of a core whose outputs depend only on its arguments.
- Bad: path handling in the core is limited to the pure path classes, so any check that needs a real filesystem, such as a symlink test, moves to the store.
- Risk: a fake can drift from the real implementation.
  Shared contract suites hold implementations to the same behavior: every `SourceAdapter` and every `BlobStore` passes one suite, and the `Transport` suite runs against both its fake and the real HTTP transport.
  We would notice drift as a contract-suite failure against the real implementation.
- Risk: a static guard sees only what is written literally.
  An import made through `exec`, `eval`, `getattr` on a module, `importlib.util`, `sys.modules`, or an entry point is invisible to it, as the guard's own documentation states.
  Ruff's [`S102`](https://docs.astral.sh/ruff/rules/exec-builtin/) and [`S307`](https://docs.astral.sh/ruff/rules/suspicious-eval-usage/), part of the `ALL` rule set we enable, flag `exec` and `eval`; only review would catch the other routes.
- Neutral: the checks bind from the first module in `_core/`.
  `_ports.py`, `_net/`, `_store/`, and `cli/` do not exist yet on the development branch, so the rules about them bind as those modules appear.

### Confirmation

- `tests/_guards/layering.py` implements the import-layering rules, including the disk modules, and follows them through provsnap's own modules, so a helper outside the core cannot import for the core what the core may not.
  `tests/unit/test_guard_layering.py` tests the guard itself on synthetic trees.
- `tests/_guards/purity.py` implements the disk rule: no `open`, no `pathlib.Path`, and nothing from `io` beyond the allowed names.
  `tests/unit/test_guard_purity.py` tests it.
- `ruff.toml` holds the `TID251` banned-API list for `_core/`, and Ruff runs in `pixi run check`, the local gate of [ADR 0046](0046-local-gates-as-the-source-of-truth.md).
- `tests/_guards/network.py` is the network guard; `pytest.toml` loads `_guards.plugin` through `addopts` (`-p`).
- `tests/contract/` holds the contract suites, which run in `pixi run check` in every test environment.
  The `SourceAdapter` suite arrives in M3a, and the suites for `Transport` and `BlobStore` arrive with the first implementations of those ports ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
  Until then, no check confirms that the fakes match real implementations.

## Pros and Cons of the Options

### A Pure Core Behind Six Ports, Enforced by Tests

The core does no I/O, six `Protocol` ports carry every effect, an AST test and Ruff enforce the boundary, and tests use fakes.

- Good, because the determinism claim becomes a set of in-memory tests.
- Good, because a library swap changes one module and no test outside it.
- Good, because a violation fails the gate on the commit that introduces it.
- Good, because the guard needs no new dependency.
- Bad, because every input that comes from an effect is passed in, which lengthens signatures and adds wiring in the engine.
- Bad, because we maintain the guard's code ourselves, including its limits on dynamic imports.

### Layering by Convention and Review

The design states the layers, and reviewers enforce them.

- Good, because it costs nothing to set up.
- Bad, because a reviewer, not a failing test, would find the first violation.
- Bad, because a transitive import through a helper module is easy to miss in a diff.

### Five Ports, Without `TableStore`

The first design had five ports: `Transport`, `BlobStore`, `Catalog`, `Clock`, and `SourceAdapter`.

- Good, because it is one port fewer.
- Bad, because it left the tables of normalized records with no port, although a bundle carries tables as well as raw files.
- Bad, because the engine would then reach Parquet files directly for table access, outside any port a fake could replace.

### Mocking Libraries in Tests

Tests patch the HTTP client or other libraries, for example with `unittest.mock`.

- Good, because a test can be written against any code without a port.
- Bad, because, as Fowler notes, mock-based tests are "more coupled to the implementation of a method".
- Bad, because replacing the HTTP library would break every test that patched it.
  None of our tests patches the HTTP library, so replacing it breaks nothing.

### Import Linter for the Layering Rules

The same contracts, written as `import-linter` configuration and checked by `lint-imports`.

- Good, because it expresses the same contracts, and its layers and independence contracts are more general than our rules.
- Good, because it is maintained by others.
- Bad, because it is one more development dependency, and its availability on conda-forge, where our environments come from, was not checked when we decided.
- Bad, because it covers imports only, so the banned-call rules (`open`, `pathlib.Path`, `datetime.datetime.now`) would still need our own AST code.
- Neutral, because we wrote the rules as a test beside the anyio argument check ([ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md)), built on the standard library's `ast` module, with no extra dependency.

## Open Questions and Further Research

- Can the guard close its dynamic-import gaps?
  It does not see imports through `getattr` on a module, `importlib.util`, `sys.modules`, or entry points.
  Banning `importlib` and `sys.modules` access in `_core/` would close most of them, and we would test that ban on a scratch branch with one deliberate violation of each kind.
  (research priority: medium)
- Should the guard also run at import time in the test process, for example by recording which modules `_core` imports while the unit tests run?
  A runtime check would catch what static analysis misses, at the cost of a second mechanism.
  We would prototype it and compare its findings with the static guard's over the current `_core/`.
  (research priority: low)
- How closely must a fake match its real implementation to be trusted?
  The contract suites test behavior we think of, and a property-based differential test, driving a fake and a real store with the same random operations, would find behavior we did not think of.
  We would measure what such a test finds against `BlobStore` once the real store exists.
  (research priority: medium)
- Would `import-linter` replace part of our guard at lower maintenance cost?
  We would check its conda-forge packaging and express our layer rules as its contracts, then compare the two on the same synthetic violations.
  (research priority: low)
- Do comparable data tools isolate their hashing from I/O?
  A short survey of DVC, DataLad, and Hugging Face datasets source code would tell us whether this design is common or a point of difference worth stating to users.
  (research priority: low)

## Related Decisions

- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the blind verifier checks the core's outputs against the specification.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of, which this boundary makes testable.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): how third-party adapters conform to the `SourceAdapter` port.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the one module that imports the HTTP library.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store and catalog behind `BlobStore`, `TableStore`, and `Catalog`.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the anyio argument check, which shares the guard's AST approach.
- [ADR 0045](0045-test-guards.md): the full set of test guards, the network guard included.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gate in which these checks run.

## References

1. [The Hexagonal (Ports & Adapters) Architecture](https://alistair.cockburn.us/hexagonal-architecture/).
   Alistair Cockburn, 2005-09-04.
   Accessed 2026-11-28.
2. [Functional Core, Imperative Shell](https://www.destroyallsoftware.com/screencasts/catalog/functional-core-imperative-shell).
   Destroy All Software (Gary Bernhardt), 2012-07-12.
   Accessed 2026-11-28.
3. [Boundaries](https://www.destroyallsoftware.com/talks/boundaries).
   Gary Bernhardt, SCNA 2012.
   Accessed 2026-11-28.
4. [Network protocols, sans I/O](https://sans-io.readthedocs.io/).
   Brett Cannon and contributors, 2016.
   Accessed 2026-11-28.
5. [h11 documentation](https://h11.readthedocs.io/en/latest/).
   The h11 project, version 0.16.0.
   Accessed 2026-11-28.
6. [httpx2 on PyPI](https://pypi.org/project/httpx2/).
   Pydantic Services Inc., version 2.16.2.
   Accessed 2026-11-28.
7. [Import Linter documentation](https://import-linter.readthedocs.io/en/stable/).
   Import Linter project, stable docs.
   Accessed 2026-11-28.
8. [banned-api (TID251)](https://docs.astral.sh/ruff/rules/banned-api/).
   Astral, Ruff documentation.
   Accessed 2026-11-28.
9. [call-datetime-now-without-tzinfo (DTZ005)](https://docs.astral.sh/ruff/rules/call-datetime-now-without-tzinfo/).
   Astral, Ruff documentation.
   Accessed 2026-11-28.
10. [PEP 544: Protocols: Structural subtyping (static duck typing)](https://peps.python.org/pep-0544/).
    Ivan Levkivskyi, Jukka Lehtosalo, Łukasz Langa; Python 3.8.
    Accessed 2026-11-28.
11. [Mocks Aren't Stubs](https://martinfowler.com/articles/mocksArentStubs.html).
    Martin Fowler, 2007-01-02.
    Accessed 2026-11-28.
12. [Software Engineering at Google, Chapter 13: Test Doubles](https://abseil.io/resources/swe-book/html/ch13.html).
    Andrew Trenk and Dillon Bly, O'Reilly, 2020.
    Accessed 2026-11-28.
13. [DVC Python API: open()](https://doc.dvc.org/api-reference/open).
    Iterative, DVC documentation.
    Accessed 2026-11-28.
14. [Hugging Face Datasets: Loading methods](https://huggingface.co/docs/datasets/package_reference/loading_methods).
    Hugging Face, datasets 5.2.0.
    Accessed 2026-11-28.
15. [exec-builtin (S102)](https://docs.astral.sh/ruff/rules/exec-builtin/).
    Astral, Ruff documentation.
    Accessed 2026-11-28.
16. [suspicious-eval-usage (S307)](https://docs.astral.sh/ruff/rules/suspicious-eval-usage/).
    Astral, Ruff documentation.
    Accessed 2026-11-28.
