# ADR 0031: The Adapter Protocol and Plugin Loading

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

An adapter connects provsnap to one provider through four methods, `resolve`, `plan`, `fetch`, and `normalize`, and each method receives an `AdapterContext` that holds a transport already bound to the adapter's declared hosts, a blob reader, and the clock.
An adapter declares its `id`, `hosts`, `normalize_version`, and `record_sets` at class level, and `normalize` yields pairs of a record-set name and a record batch.
Third-party adapters register through the `provsnap.sources` entry point, are imported only when a recipe or a lock names their ID, cannot claim a built-in ID, and cannot give their records a license.
We chose this design because our first sketch of the protocol could not be built as drawn, and because loading an entry point runs third-party code with the user's privileges.

## Context and Problem Statement

An adapter connects provsnap to one provider, behind the `SourceAdapter` port ([ADR 0008](0008-pure-core-behind-six-ports.md)).
Our first sketch of its protocol had four methods, `resolve`, `plan`, `fetch`, and `normalize`, and it could not be built as drawn:

- `resolve` and `plan` took no transport, although both need the network: the adapter for the RCSB Protein Data Bank (RCSB PDB) reads holdings files to resolve a date and runs a Search query to plan.
- `fetch` received the blob store itself.
- `normalize` yielded record batches with no record-set name, although the RCSB adapter emits four record sets with different schemas from the same responses.
  It also had no way to read blob bytes.
- The protocol lacked three things our design requires: the hosts an adapter may contact, a declaration of column roles and dates, and a transform version, `normalize_version`.

Beyond the protocol, third-party adapters, which we call plugins, register through an entry point, so a lab can add a private source without forking.
Entry points are the standard Python packaging mechanism "for an installed distribution to advertise components it provides to be discovered and used by other code".
The [entry points specification](https://packaging.python.org/en/latest/specifications/entry-points/) gives plugin loading as one use, with Pygments as the example.
The same specification leaves name clashes to the consumer: "Within a distribution, entry point names should be unique.
If different distributions provide the same name, the consumer decides how to handle such conflicts."
So nothing in the packaging standards stops any installed package from registering the name `rcsb`.

Loading an entry point imports third-party code with the user's privileges.
Discovery itself reads only metadata: the [PyPA plugin guide](https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/) of the Python Packaging Authority shows that `importlib.metadata.entry_points()` lists the registered plugins, and that a module is imported when `.load()` is called on one of them.
Installation is a separate and earlier trust decision, and the [pip documentation](https://pip.pypa.io/en/stable/topics/secure-installs/) states that by default pip "involves running arbitrary code from distributions".
A study of 174 malicious packages on npm, PyPI, and RubyGems ([Ohm et al., 2020](https://arxiv.org/abs/2005.09535)), an arXiv preprint of a conference paper at DIMVA (Detection of Intrusions and Malware, and Vulnerability Assessment), examined their behavior.
It found that 61% imitated an existing package's name through typosquatting, that 56% started their routines on installation, and that 43% exposed their behavior at run time, which is the path a plugin loader opens.
The [PyPI incident report of April 2026](https://blog.pypi.org/posts/2026-04-02-incident-report-litellm-telnyx-supply-chain-attack/) describes releases of two established packages that carried credential-harvesting malware, which "ran on install".

A plugin's records also need licenses.
A plugin that supplied its own license rules could label anything `CC0-1.0`, and its records would then travel in bundles ([ADR 0030](0030-license-engine.md)).

## Decision Drivers

- The engine never talks HTTP itself, and an adapter reaches only the hosts it declares.
- An adapter can be written, and tested, without access to the blob store, the catalog, or the lock.
- The protocol carries everything our design requires of a source: hosts, record-set schemas, column roles, dates, tiers, and `normalize_version`.
- A lock says which code produced its records, so a recipient can judge and reproduce them.
- No installed plugin can take over a built-in source or give its own records a license.
- An installed plugin that a run does not use never runs.
- Plugin loading stays in the scope of 0.1 ([ADR 0004](0004-scope-of-0-1.md)) and adds no dependency beyond the standard library.
- The protocol is stable once it is public, so it is frozen only after real adapters have used it.

## Prior Art and Market

Python projects that load plugins through entry points differ on three questions: when a plugin is imported, what happens when two plugins claim one name, and whether a plugin may replace a built-in.

[`pluggy`](https://pluggy.readthedocs.io/en/latest/), the plugin manager behind `pytest`, splits the roles: the host provides hook specifications and plugins provide hook implementations.
Its [`load_setuptools_entrypoints(group, name=None)`](https://pluggy.readthedocs.io/en/latest/api_reference.html) loads every plugin of a group unless a name is given, and `set_blocked()` blocks a plugin by name.
The `pytest` tool [loads every installed plugin](https://docs.pytest.org/en/stable/how-to/writing_plugins.html) "registered through installed third-party package entry points, unless the PYTEST_DISABLE_PLUGIN_AUTOLOAD environment variable is set", and its [plugin guide](https://docs.pytest.org/en/stable/how-to/plugins.html) says that an installed plugin needs no activation.
Eager loading suits a test runner, whose plugins are meant to change every run.

Next, the `xarray` [backend guide](https://docs.xarray.dev/en/stable/internals/how-to-add-new-backend.html) registers engines in the `xarray.backends` group, with the entry point's name as the engine name, and does not discuss conflicts.
Its [loader source](https://raw.githubusercontent.com/pydata/xarray/main/xarray/backends/plugins.py) imports every external engine when it builds the engine table and turns an import failure into a warning.
It warns and keeps one entry point when two claim one name, and it adds external engines over the built-in ones, so a third-party engine with a built-in's name replaces it.

Third, [Intake's driver documentation](https://intake.readthedocs.io/en/stable/making-plugins.html) says that "When Intake is imported, it discovers all packages installed in the current environment that advertise '`intake.drivers`'", and it lets the user's configuration set precedence on name collisions, disable a driver, or rename one.
Intake resolves conflicts by user configuration; we resolve them by refusing the run.

Fourth, OpenStack's [stevedore](https://docs.openstack.org/stevedore/latest/user/patterns_loading.html) names three patterns: drivers, of which "only one driver will be used to manage a given resource"; hooks; and extensions, of which it says: "An extension may replace core functionality or add to it."
Its [`DriverManager`](https://docs.openstack.org/stevedore/latest/user/tutorial/loading.html) loads one plugin by name and "will raise an error if more than one entry point in the namespace shares the requested name", while `ExtensionManager` loads every plugin it finds, in an undefined order.
Its [conflict resolution](https://docs.openstack.org/stevedore/latest/user/conflict_resolution.html) raises `MultipleMatches` by default for a driver, and for the extension managers it "Logs a warning listing the conflicting implementations and returns the last entry point found".
The [API reference](https://docs.openstack.org/stevedore/latest/reference/index.html) adds `list_entry_points()`, which reads the list without loading any plugin.
An adapter is a driver in stevedore's sense, and our duplicate rule matches the `DriverManager` default.

Last, [`fsspec`](https://filesystem-spec.readthedocs.io/en/latest/api.html) keeps `known_implementations`, a map from protocol names to class paths whose imports happen "when used for the first time".
`register_implementation(name, cls, clobber=False)` raises if the protocol name already exists, and a class given as a string is added "so the import is deferred until the filesystem is actually used".
The `clobber=False` refusal applies only to a program that calls `register_implementation` itself.
Third-party filesystem implementations [register through the `fsspec.specs` entry point group](https://filesystem-spec.readthedocs.io/en/latest/developer.html).
The `fsspec` library imports lazily by name, as we do, and still allows an entry point to replace a built-in.
Its [entry-point loader](https://raw.githubusercontent.com/fsspec/filesystem_spec/master/fsspec/__init__.py) registers each entry point with `clobber=True`, so it replaces a protocol already registered, including a built-in one.
When two entry points share a name, it keeps the first one found and skips the others without an error.

| Tool | When plugin code is imported | Two plugins claim one name | Plugin claims a built-in name | Records which plugin ran |
| --- | --- | --- | --- | --- |
| `pytest` with `pluggy` | At startup, every installed plugin, unless autoload is disabled | Not stated in the pages we read; registering the same plugin twice raises an error | A built-in can be blocked with `-p no:NAME` | Not stated in the pages we read |
| `xarray` | When the engine table is first built, every external engine | Warns and keeps one | The external engine replaces the built-in | Not stated |
| Intake v1 | Drivers are discovered when `intake` is imported | User configuration sets precedence | User configuration decides | Not stated |
| stevedore `DriverManager` | When the named driver is requested | Raises `MultipleMatches` | No built-in concept | Not stated |
| stevedore `ExtensionManager` | Every plugin in the namespace | Warns and keeps the last one found | An extension may replace core behavior | Not stated |
| `fsspec` | On first use of the protocol | The first entry point found is kept; later ones are skipped silently | The entry point replaces the built-in (`clobber=True`) | Not stated |
| provsnap | Only when a recipe or a lock names the ID | Usage error | Usage error | Distribution name and version, in the lock's `context` field |

Python itself gains lazy imports through [PEP 810](https://peps.python.org/pep-0810/), a Python Enhancement Proposal that is final for Python 3.15 and adds a `lazy import` statement whose target "is not loaded until the first time the name is accessed".
Provsnap supports Python 3.12 to 3.15 ([ADR 0007](0007-supported-platforms-and-python-versions.md)), so our lazy loading does not use that syntax: the loader reads entry-point metadata through [`importlib.metadata`](https://docs.python.org/3/library/importlib.metadata.html), selects by group and name, and calls `EntryPoint.load()` for one ID only.
The same module gives `EntryPoint.dist`, whose `name` and `version` are what the lock records.

Lazy loading has a limit: an installed package can run code without being imported by name.
The [`site` documentation](https://docs.python.org/3/library/site.html) states that lines of a `.pth` file that start with `import` are executed at startup, deprecated in Python 3.15 but still run, and that such lines run "regardless of whether a particular module is actually going to be used".
Lazy loading keeps an unrelated plugin's entry point from running; it does not make installing an untrusted package safe.

The plugin mechanism also has users we expect: labs and companies with a private or niche source, such as an internal assay database, that they want pinned in the same lock as public data.
Without a plugin mechanism they would fork a tool or keep their own retrieval scripts beside it.
None of the loaders above documents, in the pages we read, a record of which plugin produced which output, and none ties a plugin to a license check, although none of them is a data-provenance tool.
A plugin is ordinary installed code, it cannot change how a built-in source behaves, and its records are not redistributed until our registry covers them.

## Considered Options

1. A revised protocol with a bound context and class-level declarations, and plugins loaded lazily by ID, with reserved built-in IDs, recorded provenance, and licenses only from the built-in registry (chosen).
2. Freezing the first sketch and adjusting it while the first adapter is built.
3. No entry-point loading in 0.1.
4. License rules supplied by a plugin.
5. Discovering and importing every installed plugin at startup, as `pytest` and `xarray` do.
6. Running plugins in a sandbox.

## Decision Outcome

We chose option 1.
A bound transport makes it possible to check two rules for well-behaved adapters: the engine never talks HTTP itself, and an adapter declares its hosts.
Class-level declarations give the engine and the contract suite everything they need without running the adapter.
Lazy loading keeps an unrelated installed plugin from running at all, reserved IDs keep a plugin from taking over a built-in source, and licenses from the built-in registry alone keep a plugin from labeling its own records.
The cost is a public protocol that we must keep stable, which is why it becomes public only at the 0.1 release.

### Rules

- An adapter answers four questions about one provider: which release, which files, how to fetch them, and how to turn them into records.
  It does not hash, assign licenses, or write the lock.
- Every method takes an `AdapterContext`, which holds a transport already bound to the adapter's declared hosts, a blob reader, and the clock.
- `fetch` has a default implementation, so most adapters write only `resolve`, `plan`, and `normalize`.
- An adapter declares, at class level, its `id`, its `hosts`, its `normalize_version`, and its `record_sets`.
  `record_sets` maps each record-set name to its Apache Arrow schema, column roles, `_id` template, date basis, and tier ([ADR 0026](0026-as-of-tiers.md)).
- `normalize` yields pairs of a record-set name and a record batch.
- The adapter contract suite fails an adapter if a declaration is missing, or if the adapter contacts an undeclared host through its context.
- Third-party adapters register through the `provsnap.sources` entry point.
- The IDs of the built-in adapters are reserved.
  A plugin that claims one, or two plugins that claim the same ID, is a usage error.
- A plugin is imported only when a recipe or a lock names its ID.
- The lock's `context` field records the distribution name and version of every adapter in the run.
- Records from a third-party adapter are unverified unless the built-in license registry has rules for that source ([ADR 0030](0030-license-engine.md)).
  A user-supplied overlay of the registry is not part of 0.1.
- The documentation states that a plugin is code the user runs, with no sandbox.
- The protocol becomes public at the 0.1 release, after the three built-in adapters and a built-in fixture adapter have used it.

### Consequences

- Good: the engine never talks HTTP itself, and an adapter using its context reaches only its declared hosts.
  Both rules hold for well-behaved adapters, and the contract suite checks them.
- Good: lazy loading keeps an unrelated installed plugin from running at all.
- Good: a plugin can neither take over a built-in source nor give its own records a license.
- Good: a lock built with a plugin names the distribution and version that produced its records, so a recipient knows what to install to rebuild it.
- Bad: a hostile plugin is not contained, because it runs with the user's privileges, as any installed package does.
- Bad: a plugin's records are unverified until we write rules for its source, so they are left out of bundles and a lock that holds them is never `ok`.
  A lab that wants its own rules has to wait for a later mechanism.
- Bad: a usage error on a duplicate ID stops the run, and no plugin can replace a built-in adapter; the run proceeds only once the conflicting package is uninstalled.
- Risk: the protocol can still change until 0.1, and its contract suite becomes public with it ([ADR 0011](0011-public-api-shape.md)).
  A plugin written against a prerelease may break, which the plugin's author would see as failures when running the public contract suite.
- Risk: some plans depend on data that only a fetch reveals: a PubChem selection by heading fetches, by default, the compounds its annotations link ([ADR 0035](0035-pubchem-fetch-paths.md)), so one `plan` before one `fetch` cannot count those requests.
  The request ceiling would then act late in a run, which the open question below addresses.
- Risk: the bound transport constrains only an adapter that uses it.
  The contract suite cannot detect a plugin that opens its own sockets.

### Confirmation

- The adapter contract suite, under `tests/contract/`, fails an adapter that lacks any declaration or contacts an undeclared host through its context.
- Unit tests cover a plugin that shadows a built-in ID and two plugins with one ID, both exiting with the usage code ([ADR 0013](0013-exit-codes-and-error-model.md)), and lazy import: after a run, an unrelated plugin's module is absent from `sys.modules`.
- A unit test checks that a third-party adapter's records are tagged `LicenseRef-provsnap-unverified` when the registry has no rules for its source.
- None of these tests exists yet on `dev`, which holds only the contract-suite README; they arrive with the first adapter milestone.

## Pros and Cons of the Options

### A Revised Protocol with Lazy, Reserved, Recorded Plugins

The protocol of the Rules above, with entry-point plugins imported by ID on demand.

- Good, because every method has what it needs: a host-bound transport, a blob reader, and the clock.
- Good, because the declarations let the contract suite check an adapter without running a provider query.
- Good, because an installed but unused plugin never runs, and a plugin cannot shadow a built-in source.
- Good, because the lock records which distribution produced the records.
- Bad, because it is more protocol to write and keep stable than the first sketch.
- Neutral, because a plugin is still trusted code once it is imported.

### Freezing the First Sketch and Adjusting It While the First Adapter Is Built

Keep the four-method sketch and fix it during the first adapter milestone.

- Good, because no design work is needed before the milestone.
- Bad, because the sketch could not be built as drawn: `resolve` and `plan` had no transport, `fetch` held the blob store, and `normalize` could not name record sets or read blobs.
- Bad, because changes made under the pressure of one adapter tend to fit that adapter, not the next two.

### No Entry-Point Loading in 0.1

Ship only the built-in adapters and add plugins later.

- Good, because the reserved-ID, lazy-import, and provenance rules would not be needed yet.
- Bad, because it would narrow the scope of 0.1, which stays as planned ([ADR 0004](0004-scope-of-0-1.md)).
- Bad, because a lab with a private source would have to fork provsnap.

### License Rules Supplied by a Plugin

Let a plugin ship rules for its own records.

- Good, because a plugin's records could be verified without waiting for us.
- Bad, because a plugin could then label any record `CC0-1.0`, and its records would travel in bundles.
- Bad, because a license fact would then rest on code that we have not reviewed, not on a cited statement.

### Discovering and Importing Every Installed Plugin at Startup

Import every `provsnap.sources` entry point when provsnap starts, as `pytest` and `xarray` do.

- Good, because a broken plugin is noticed at once, and a list of available sources is easy to build.
- Bad, because every installed plugin would run on every command, even one that never touches its source.
- Bad, because a failure in an unrelated plugin would reach every run, or be hidden as a warning, as `xarray` does.
- Neutral, because listing the available IDs needs only the metadata, which `importlib.metadata` reads without importing anything.

### Running Plugins in a Sandbox

Run third-party adapters in a separate, confined process.

- Good, because it would contain a hostile plugin.
- Bad, because operating-system confinement differs between Linux and macOS, the two platforms we support ([ADR 0007](0007-supported-platforms-and-python-versions.md)), and we know of no confinement mechanism that works the same way on both.
- Bad, because installing a package can already run its code, as the pip documentation states, and a sandbox at run time would not cover the installation.

## Open Questions and Further Research

- How should a lab give its own source license rules?
  One mechanism is a user-supplied overlay of the registry, recorded by digest in the lock's `licensing` part; it is not part of 0.1, and its effect on bundles and verdicts needs its own design (research priority: high).
- How does the protocol plan a fetch that depends on fetched data, such as the compounds that PubChem annotations link?
  A second `plan` step after the first `fetch`, or a rule that `plan` may read the annotation pages, are candidates; either decides when the request ceiling of [ADR 0035](0035-pubchem-fetch-paths.md) can refuse a plan (research priority: high).
- How do the labs and companies we expect to write plugins actually install and pin them, and would they accept a duplicate-ID error as the only way to replace a built-in?
  A short survey of prospective users would tell us whether the usage error is the right default (research priority: medium).
- Can the contract suite detect an adapter that bypasses its context, for example by running the suite with the network guard of our tests and failing on any non-loopback socket?
  It would catch an accidental bypass, not a deliberate one, and we have not tried it (research priority: medium).
- Should provsnap warn when an installed package ships executable `.pth` lines or Python 3.15 `.start` files, which the [`site` documentation](https://docs.python.org/3/library/site.html) describes as startup entry points that are run at every interpreter start?
  The `site` documentation shows that these run at every start, which our lazy loading cannot prevent; a warning may be noise for most users (research priority: low).
- Once Python 3.15 is the floor, would the `lazy import` of PEP 810 simplify the loader?
  It would not change the rules, only their implementation (research priority: low).

## Related Decisions

- [ADR 0004](0004-scope-of-0-1.md): keeps entry-point loading in the scope of 0.1.
- [ADR 0008](0008-pure-core-behind-six-ports.md): defines the `SourceAdapter` port that this protocol fills.
- [ADR 0011](0011-public-api-shape.md): the public API, which the protocol and its contract suite join at 0.1.
- [ADR 0013](0013-exit-codes-and-error-model.md): the usage error for a shadowing or duplicate plugin.
- [ADR 0026](0026-as-of-tiers.md): the tier that each record set declares.
- [ADR 0030](0030-license-engine.md): the license engine, which leaves a plugin's records unverified without built-in rules.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport that the context binds to an adapter's hosts.
- [ADR 0033](0033-network-politeness.md): the rate limits that every adapter's requests pass through.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem adapter, whose linked compounds the open planning question concerns.

## References

1. [Entry points specification](https://packaging.python.org/en/latest/specifications/entry-points/).
   Python Packaging Authority, Python Packaging User Guide, last updated 2026-11-26.
   Accessed 2026-11-28.
2. [Creating and discovering plugins](https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/).
   Python Packaging Authority, Python Packaging User Guide, last updated 2026-11-26.
   Accessed 2026-11-28.
3. [Secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/).
   The pip developers, pip documentation v26.3.
   Accessed 2026-11-28.
4. [Backstabber's Knife Collection: A Review of Open Source Software Supply Chain Attacks](https://arxiv.org/abs/2005.09535).
   Marc Ohm, Henrik Plate, Arnold Sykosch, and Michael Meier, arXiv:2005.09535v1, 2020, preprint of the DIMVA 2020 paper.
   Accessed 2026-11-28.
5. [Incident Report: LiteLLM/Telnyx supply-chain attacks, with guidance](https://blog.pypi.org/posts/2026-04-02-incident-report-litellm-telnyx-supply-chain-attack/).
   Seth Larson and Mike Fiedler, The Python Package Index Blog, 2026-04-02.
   Accessed 2026-11-28.
6. [pluggy](https://pluggy.readthedocs.io/en/latest/).
   pytest-dev, pluggy 1.7.1.dev29 documentation.
   Accessed 2026-11-28.
7. [pluggy API Reference](https://pluggy.readthedocs.io/en/latest/api_reference.html).
   pytest-dev, pluggy 1.7.1.dev29 documentation.
   Accessed 2026-11-28.
8. [Writing plugins](https://docs.pytest.org/en/stable/how-to/writing_plugins.html).
   pytest-dev team, pytest stable documentation.
   Accessed 2026-11-28.
9. [How to install and use plugins](https://docs.pytest.org/en/stable/how-to/plugins.html).
   pytest-dev team, pytest stable documentation.
   Accessed 2026-11-28.
10. [Patterns for Loading](https://docs.openstack.org/stevedore/latest/user/patterns_loading.html).
    OpenStack, stevedore 5.10.0.dev14 documentation, last updated 2026-08-19.
    Accessed 2026-11-28.
11. [Loading the Plugins](https://docs.openstack.org/stevedore/latest/user/tutorial/loading.html).
    OpenStack, stevedore 5.10.0.dev14 documentation, last updated 2026-08-27.
    Accessed 2026-11-28.
12. [Resolving Conflicts](https://docs.openstack.org/stevedore/latest/user/conflict_resolution.html).
    OpenStack, stevedore 5.10.0.dev14 documentation, last updated 2026-08-19.
    Accessed 2026-11-28.
13. [stevedore API Reference](https://docs.openstack.org/stevedore/latest/reference/index.html).
    OpenStack, stevedore 5.10.0.dev14 documentation, last updated 2026-08-19.
    Accessed 2026-11-28.
14. [fsspec API Reference](https://filesystem-spec.readthedocs.io/en/latest/api.html).
    fsspec developers, fsspec 2026.9.0 documentation.
    Accessed 2026-11-28.
15. [Developing with fsspec](https://filesystem-spec.readthedocs.io/en/latest/developer.html).
    fsspec developers, fsspec 2026.9.0 documentation.
    Accessed 2026-11-28.
16. [fsspec/__init__.py](https://raw.githubusercontent.com/fsspec/filesystem_spec/master/fsspec/__init__.py).
    fsspec developers, `master` branch.
    Accessed 2026-11-28.
17. [Making Drivers](https://intake.readthedocs.io/en/stable/making-plugins.html).
    Anaconda, Intake stable (v1) documentation.
    Accessed 2026-11-28.
18. [How to add a new backend](https://docs.xarray.dev/en/stable/internals/how-to-add-new-backend.html).
    xarray Developers, last updated 2026-09-29.
    Accessed 2026-11-28.
19. [xarray/backends/plugins.py](https://raw.githubusercontent.com/pydata/xarray/main/xarray/backends/plugins.py).
    xarray Developers, commit 6fabf1a, 2026-11-13.
    Accessed 2026-11-28.
20. [PEP 810: Explicit lazy imports](https://peps.python.org/pep-0810/).
    Pablo Galindo Salgado and others, Python Enhancement Proposals, Final, Python 3.15.
    Accessed 2026-11-28.
21. [importlib.metadata: Accessing package metadata](https://docs.python.org/3/library/importlib.metadata.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
22. [site: Site-specific configuration hook](https://docs.python.org/3/library/site.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
