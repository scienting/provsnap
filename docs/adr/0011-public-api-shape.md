# ADR 0011: The Shape of the Public Python API

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap's Python API is eight synchronous functions, `lock`, `sync`, `bundle`, `verify`, `diff`, `licenses`, `derive`, and `export`, with the same functions as coroutines in `provsnap.aio`.
A lock is a pure `LockFile` model with no store access, and a `Snapshot` handle pairs it with a store to read record sets as Arrow tables.
`sync` takes a bundle as `bundle=`, the adapter contract suite and its fakes are public in `provsnap.testing`, and the stated public surface follows a two-minor-release deprecation policy.
We settled these points now because each is cheap to change before 0.1 and a breaking change after it.

## Context and Problem Statement

Three interfaces expose one engine: a command-line interface (CLI) for people and CI, a Python API for pipelines and notebooks, and the recipe file as the declarative form.
Our first sketch of the Python API had three details that would be hard to change after 0.1:

- `lock.record_set(...).to_arrow()` read tables from the store through the lock, which the package layout defines as a frozen model in the pure core.
- `ps.sync(..., source="…bundle")` used "source" for the path of a bundle, while everywhere else a source is a data provider.
- A third-party adapter was to prove itself by running the adapter contract suite, which makes that suite and its fakes part of the public API.

The first detail contradicts the pure core of [ADR 0008](0008-pure-core-behind-six-ports.md).
The second gives one word two meanings in the API's main nouns, and the third makes a promise without saying so.
[Hyrum's Law](https://www.hyrumslaw.com/) states the general risk behind that third detail.
It says: "With a sufficient number of users of an API, it does not matter what you promise in the contract: all observable behaviors of your system will be depended on by somebody."
The public surface also needs an exact statement.

## Decision Drivers

- The pure core keeps no disk or network access, including through methods on its models.
- Each term in the API has one meaning.
- Every promise the project makes to users is stated, and covered by a deprecation policy.
- The API works in scripts, notebooks, and async applications.
- Results interoperate with the data frame libraries researchers already use, without provsnap depending on them.
- A snapshot is changed only by producing a new one, so a lock is never edited in place.
- Failures can be handled by code, not by matching message text.

## Prior Art and Market

HTTPX "offers a standard synchronous API by default, but also gives you the option of an async client if you need it", according to its [async documentation](https://www.python-httpx.org/async/), and that async client is a separate `AsyncClient` class.
Our split is similar in spirit: plain functions for the common case, and a parallel `provsnap.aio` module with the same names as coroutines ([ADR 0009](0009-anyio-for-concurrency.md)).
The public API is module-level functions, and a provsnap call carries its state in the lock and the store.
[Requests](https://docs.python-requests.org/en/latest/user/advanced/) instead keeps shared state in a `Session`, which "allows you to persist certain parameters across requests".

DVC's [Python API](https://doc.dvc.org/api-reference) provides "programmatic access to the data or models stored and versioned in DVC repositories".
Its [`dvc.api.open`](https://doc.dvc.org/api-reference/open) opens a tracked file at a `rev` ("any revision such as a branch or tag name, commit hash, or experiment name") and "makes a direct connection to remote storage".
The same pattern appears in Hugging Face's [`datasets.load_dataset`](https://huggingface.co/docs/datasets/package_reference/loading_methods), which takes a `revision`, a "commit SHA or a git tag of the dataset repository", and caches data "in typed Arrow tables".
Both tie a version identifier to data access in one call.
Ours separates the two: the `LockFile` is the identifier and reads nothing, and the `Snapshot` reads through a store.

The `Snapshot` returns Arrow tables, which pandas and Polars read in one call.
The pandas library converts a `pyarrow.Table` with [`Table.to_pandas(types_mapper=pd.ArrowDtype)`](https://pandas.pydata.org/docs/user_guide/pyarrow.html), and names Arrow as the basis for interoperability with other data frame libraries.
[`polars.from_arrow`](https://docs.pola.rs/api/python/stable/reference/api/polars.from_arrow.html) "will be zero copy for the most part".
A further route needs no pyarrow at all: the [Arrow PyCapsule Interface](https://arrow.apache.org/docs/format/CDataInterface/PyCapsuleInterface.html) lets libraries exchange Arrow data, where earlier approaches "always required PyArrow to be installed".
Returning Arrow lets each user pick a data frame library without provsnap depending on any of them.

A public API must first be declared: [Semantic Versioning 2.0.0](https://semver.org/) begins "Software using Semantic Versioning MUST declare a public API".
[PEP 8](https://peps.python.org/pep-0008/) says "Documented interfaces are considered public" and that an interface inside an internal package, module, or class is internal too, the rule we apply to names under a leading underscore.
SemVer also says that in major version zero "Anything MAY change at any time" and "The public API SHOULD NOT be considered stable".
Deprecation periods vary across the projects our users know:

| Project | Deprecation rule | Source |
| --- | --- | --- |
| CPython | The warning appears in "at least two minor Python versions"; five years preferred | [PEP 387](https://peps.python.org/pep-0387/) |
| NumPy | Removal "after at least 2 releases" on a six-monthly cycle, and at least one year if the cycle changes | [NEP 23](https://numpy.org/neps/nep-0023-backwards-compatibility.html) |
| pandas | Deprecation in minor releases, enforced only in major releases | [pandas policies](https://pandas.pydata.org/docs/development/policies.html) |
| pydantic | Deprecated functionality is not removed until the next major release | [pydantic version policy](https://pydantic.dev/docs/validation/latest/get-started/version-policy/) |
| SemVer | Deprecate in a minor release; anything may change in 0.y | [semver.org](https://semver.org/) |
| provsnap | Two minor releases of warning before removal, `provsnap.testing` included | This record |

Our rule is closest to CPython's and NumPy's, and it is stricter than SemVer requires before 1.0.

These choices serve different users.
We expect researchers in notebooks to use the synchronous functions and to convert Arrow tables to pandas or Polars.
We expect pipeline authors and companies embedding provsnap in services to use `provsnap.aio`.
Data publishers and third parties who write adapters for new sources depend on `provsnap.sources` and `provsnap.testing`, and on the deprecation policy that covers them.

## Considered Options

1. The API as decided here: a pure `LockFile`, a store-backed `Snapshot`, `bundle=`, a public `provsnap.testing`, and a stated public surface (chosen).
2. The API as first sketched.

## Decision Outcome

We chose option 1.
It keeps the core pure, gives "source" one meaning, and states the promise about the contract suite instead of making it by accident.
Each change is cheap now; after 0.1 each would be a breaking change under our own deprecation policy.

### Rules

- The public functions are `lock`, `sync`, `bundle`, `verify`, `diff`, `licenses`, `derive`, and `export`.
  They are synchronous, and `provsnap.aio` offers the same functions as coroutines ([ADR 0009](0009-anyio-for-concurrency.md)).
- A lock is a pure `LockFile` model in the core, which does no disk or network access.
- A `Snapshot` handle in the engine pairs a `LockFile` with a store, and offers `record_set()`.
- `sync` takes a bundle as `sync(lock, bundle=path)`.
  The word "source" means a data provider everywhere in the API.
- A public module, `provsnap.testing`, holds the adapter contract suite and the fakes it runs against.
- Record sets come back as Arrow tables or datasets.
  Conversion to pandas, Polars, or a PyTorch dataset is left to the caller in 0.1.
- `derive` is the only way to change a snapshot.
  It writes a new lock with its own snapshot ID and a pointer to its parent ([ADR 0027](0027-derivation-records.md)), and a lock is never edited in place.
- Every failure raises a typed exception with a stable code ([ADR 0013](0013-exit-codes-and-error-model.md)).
- The public surface is what `provsnap`, `provsnap.aio`, and `provsnap.testing` export, the adapter base in `provsnap.sources`, the CLI, and the lock schema.
  Anything else is private and may change.
- A deprecation in the public surface warns for two minor releases before the name is removed, and `provsnap.testing` is covered too.

### Consequences

- Good: the pure core keeps no disk or network access, and the layering guard of [ADR 0008](0008-pure-core-behind-six-ports.md) fails if `_core` gains any.
- Good: reading a record set needs a store, through a `Snapshot`, and a `LockFile` alone needs none, so a lock can be parsed, checked for structure, and compared by its snapshot ID and record-set digests on a machine with no store.
- Good: a third-party adapter is tested with the same suite and fakes as the built-in adapters, and changes to them follow the deprecation policy.
- Good: Arrow results reach pandas and Polars in one call, with no data frame library in provsnap's dependencies.
- Bad: the contract suite and its fakes become API we must keep stable, which slows changes to them.
- Bad: two types, `LockFile` and `Snapshot`, replace the sketch's one, so users learn one more name.
- Neutral: the adapter protocol itself becomes public at the 0.1 release ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- Risk: each change is cheap before 0.1 and would be a breaking change after it, so any detail we miss now is costly later.
  Under [Hyrum's Law](https://www.hyrumslaw.com/), users may also depend on private names; we would notice through issues that cite underscore modules.

### Confirmation

- The layering guard, `tests/_guards/layering.py`, fails if `_core` gains I/O, which covers the pure `LockFile` ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- The public API arrives in M3a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)); until then, nothing checks the list of public names.
  A test that compares each public module's `__all__` with a committed list would hold the surface fixed.
- The deprecation policy has no automated check before the first deprecation.

## Pros and Cons of the Options

### The API as Decided

A pure `LockFile`, a store-backed `Snapshot`, `sync(lock, bundle=path)`, a public `provsnap.testing`, a stated public surface, and a two-minor-release deprecation policy.

- Good, because the pure core stays pure, and the guard enforces it.
- Good, because each word has one meaning.
- Good, because the contract suite's status is stated, so third-party adapter authors know what they can rely on.
- Good, because the deprecation rule is close to the written policies of CPython ([PEP 387](https://peps.python.org/pep-0387/)) and NumPy ([NEP 23](https://numpy.org/neps/nep-0023-backwards-compatibility.html)).
- Bad, because `provsnap.testing` and its fakes must now be kept stable.
- Bad, because the two-type split adds a concept.

### The API as First Sketched

`lock.record_set(...).to_arrow()` on the lock itself, `sync(..., source=bundle_path)`, and an implicitly public contract suite.

- Good, because it is one type and one call shorter for the common read.
- Bad, because it put store access on a model of the pure core.
- Bad, because it gave "source" two meanings.
- Bad, because it made the contract suite public without saying so.
- Bad, because each of these details would be a breaking change to fix after 0.1.

## Open Questions and Further Research

- Should record sets also be offered through the Arrow PyCapsule Interface, so that consumers need not import pyarrow types directly?
  `pyarrow` is already a provsnap dependency, so the gain is for consumers such as Polars; we would check which of our target libraries accept capsule objects.
  (research priority: low)
- How do researchers expect to load a provsnap snapshot into PyTorch or Hugging Face datasets?
  Version 0.1 leaves this to the caller; a short user study with three or four labs, and a look at how Hugging Face datasets wraps Arrow tables, would decide whether 0.2 needs an adapter.
  (research priority: medium)
- Is two minor releases the right deprecation window for a tool whose locks may be verified years later?
  The window covers the Python API; the lock format has its own rule ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
  A comparison with how DVC and Hugging Face datasets have handled API removals, and asking early users, would tell us whether to lengthen it at 1.0.
  (research priority: low)
- What exactly does `provsnap.testing` export, and how much of the fakes' behavior is promised?
  The adapter protocol of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) will settle part of it, and writing one third-party adapter against the module before 0.1 would test the rest.
  (research priority: medium)
- Do users want a client object, in the style of a Requests `Session`, to hold a store path and network settings across calls?
  We would learn this from early notebook users; adding one later is not a breaking change.
  (research priority: low)

## Related Decisions

- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core that `LockFile` lives in.
- [ADR 0009](0009-anyio-for-concurrency.md): the synchronous functions and `provsnap.aio`.
- [ADR 0012](0012-typer-with-a-cli-contract-test.md): the CLI, the other public surface.
- [ADR 0013](0013-exit-codes-and-error-model.md): the typed exceptions and their stable codes.
- [ADR 0027](0027-derivation-records.md): what `derive` records.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the adapter protocol, public at 0.1.
- [ADR 0038](0038-bundle-verification.md): how `sync` verifies a bundle.

## References

1. [Hyrum's Law](https://www.hyrumslaw.com/).
   Hyrum Wright.
   Accessed 2026-11-28.
2. [HTTPX: Async Support](https://www.python-httpx.org/async/).
   Encode, HTTPX documentation.
   Accessed 2026-11-28.
3. [Requests: Advanced Usage](https://docs.python-requests.org/en/latest/user/advanced/).
   Requests project, latest docs.
   Accessed 2026-11-28.
4. [DVC Python API reference](https://doc.dvc.org/api-reference).
   Iterative, DVC documentation.
   Accessed 2026-11-28.
5. [DVC Python API: open()](https://doc.dvc.org/api-reference/open).
   Iterative, DVC documentation.
   Accessed 2026-11-28.
6. [Hugging Face Datasets: Loading methods](https://huggingface.co/docs/datasets/package_reference/loading_methods).
   Hugging Face, datasets 5.2.0.
   Accessed 2026-11-28.
7. [pandas: PyArrow Functionality](https://pandas.pydata.org/docs/user_guide/pyarrow.html).
   pandas development team, stable docs.
   Accessed 2026-11-28.
8. [polars.from_arrow](https://docs.pola.rs/api/python/stable/reference/api/polars.from_arrow.html).
   Polars project, stable docs.
   Accessed 2026-11-28.
9. [The Arrow PyCapsule Interface](https://arrow.apache.org/docs/format/CDataInterface/PyCapsuleInterface.html).
   Apache Arrow project, version 26.0.1.
   Accessed 2026-11-28.
10. [Semantic Versioning 2.0.0](https://semver.org/).
    Tom Preston-Werner, specification 2.0.0.
    Accessed 2026-11-28.
11. [PEP 8: Style Guide for Python Code](https://peps.python.org/pep-0008/).
    Guido van Rossum, Barry Warsaw, Alyssa Coghlan.
    Accessed 2026-11-28.
12. [PEP 387: Backwards Compatibility Policy](https://peps.python.org/pep-0387/).
    Benjamin Peterson.
    Accessed 2026-11-28.
13. [NEP 23: Backwards compatibility and deprecation policy](https://numpy.org/neps/nep-0023-backwards-compatibility.html).
    Ralf Gommers, NumPy.
    Accessed 2026-11-28.
14. [pandas: Policies](https://pandas.pydata.org/docs/development/policies.html).
    pandas development team, pandas 3.1.1.
    Accessed 2026-11-28.
15. [Pydantic: Version Policy](https://pydantic.dev/docs/validation/latest/get-started/version-policy/).
    Pydantic, latest docs.
    Accessed 2026-11-28.
