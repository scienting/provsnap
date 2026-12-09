# ADR 0029: What `snapshot_id` Is a Function Of

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

`snapshot_id` is the SHA-256 of the RFC 8785 text of `content`, and `content` is a pure function of three inputs: the normalized recipe, the upstream state that the run observed, and the versions of the transforms that ran.
`content` does not depend on the time, the machine, the Python or `pyarrow` version, the batch size, the order of requests, or the byte layout of a response.
The license assessment sits outside `content`, except where a selection itself filters by license label.
Three criteria test the claim: a replay test in the local gate, a two-store test for `exact` sources, and live evidence for the other tiers.
We chose this scope because our first promise, equal IDs across machines for the same upstream state, could not hold as written for sources that drift or return volatile bytes.

## Context and Problem Statement

Determinism is the product claim of provsnap, and the pure core is how we keep it ([ADR 0008](0008-pure-core-behind-six-ports.md)).
Our first design promised that two machines that lock the same recipe against the same upstream state get the same snapshot ID, and we planned to test that on Linux and macOS.
Four things stand in the way of that promise as written.

- Upstream state moves.
  RCSB metadata is current-only, so RCSB record sets drift weekly, and PubChem record sets drift as well, except assay rows read at pinned versions ([ADR 0026](0026-as-of-tiers.md), [ADR 0057](0057-pubchem-bioactivities.md)).
- Response bytes are volatile.
  In our probes, two identical RCSB Search requests returned different bytes, because each response carries a fresh `query_id`.
  Hashing responses into `content` would change the ID on every run.
- License rules and transform versions are inputs too.
  The same recipe on the same upstream state would get a new ID after a correction to the license registry, unless licensing sits outside `content`.
- macOS is not tested yet ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
  It stays a supported platform and remains unverified until macOS continuous integration (CI) is turned on, so a Linux-to-macOS comparison cannot gate a release today.

The interpreter adds sources of variation of its own, which a pure function must not see.
Python seeds the hashes of `str` and `bytes` with "a random value" unless `PYTHONHASHSEED` is set, so hash values "are not predictable between repeated invocations of Python" ([Python command line](https://docs.python.org/3/using/cmdline.html)).
Any order that follows those hashes, such as the iteration order of a set of strings, can change from one run to the next.
Dictionaries are safer: "the insertion-order preservation nature of dict objects has been declared to be an official part of the Python language spec" ([What's New in Python 3.7](https://docs.python.org/3/whatsnew/3.7.html)).
Their insertion order still depends on the order in which data arrived.
Float formatting, a third source, changed once already: before Python 3.1, `repr()` "would choose the one with 17 significant digits", and since then Python "is now able to choose the shortest of these" ([Python floating point](https://docs.python.org/3/tutorial/floatingpoint.html)).
Every supported version, 3.12 to 3.15, chooses the shortest form.
The tables of the Unicode Character Database (UCD), a fourth source, differ by interpreter: the `unicodedata` module of Python 3.12 is compiled from "UCD version 15.0.0" and that of Python 3.15 from "UCD version 17.0.0" ([Python 3.12 Unicode database](https://docs.python.org/3.12/library/unicodedata.html), [Python 3.15 Unicode database](https://docs.python.org/3/library/unicodedata.html)).
Any rule that consults those tables can give different answers on supported versions.

Canonical encoding removes part of this variation.
RFC 8785 fixes the encoding of `content` once it is built: properties are sorted by code-unit value, numbers are serialized as ECMA-262 specifies, and "array element order MUST NOT be changed" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
That last rule means canonical JSON alone does not make `content` deterministic: every array must be sorted before encoding, by a key that the specification names.

## Decision Drivers

- The claim we make is one that provsnap itself can keep and that a test can check.
- The claim does not depend on whether upstream moves, and upstream drift is reported as drift, not as a failure of determinism.
- No value from the clock, the machine, the interpreter, or the network layout enters `content`.
- A license correction does not change the ID of byte-identical data.
- The test that checks the claim runs locally, with no network.
- The words "same machine" and "second machine" have one meaning in every exit criterion.

## Prior Art and Market

Reproducible builds set the pattern.
"A build is reproducible if given the same source code, build environment and build instructions, any party can recreate bit-by-bit identical copies of all specified artifacts".
The relevant attributes of the environment are "defined by the authors or distributors" ([reproducible-builds.org](https://reproducible-builds.org/docs/definition/)).
Our statement has the same shape: it names the inputs, and it names what must not matter.
The best-known source of variation in builds is the clock: software packages often cannot be reproduced "because they embed compile-time timestamps into generated files".
The specification's remedy is that "Build processes MUST use this variable for embedded timestamps in place of the 'current' date and time" ([the SOURCE_DATE_EPOCH specification](https://reproducible-builds.org/specs/source-date-epoch/)).
We go one step further and keep the clock out of `content` entirely: no run timestamp is recorded there.

Nix goes beyond comparing outputs and names them by their inputs: "Each output path is a concatenation of the cryptographic hash of all build inputs, the `name` attribute and the output name" ([Nix manual](https://nix.dev/manual/nix/2.31/store/building)).
A snapshot ID that is a function of its declared inputs is the same idea, applied to data rather than to builds.

The scientific definition matches the replay criterion.
The National Academies define reproducibility as "obtaining consistent computational results using the same input data, computational steps, methods, code, and conditions of analysis" ([National Academies 2019](https://www.nationalacademies.org/read/25303/chapter/2)).
The replay test is computational reproducibility in that sense, for the step that provsnap performs: recorded inputs in, byte-identical `content` out.
The two other criteria test something closer to whether upstream still serves the same input data.

| Approach | Declared inputs | Excluded from the identity | How the claim is tested |
| --- | --- | --- | --- |
| Reproducible builds | Source code, build environment, build instructions | Embedded build time, through `SOURCE_DATE_EPOCH` | Independent rebuilds compared bit for bit |
| Nix | All build inputs, name, output name | Anything not declared as an input | The output path is the hash of the inputs |
| Data tools that hash files (`dvc.lock`, Pooch's registry) | Files (Pooch); dependencies, outputs, and parameters (`dvc.lock`) | Not stated in the cited docs | A hash mismatch on fetch (Pooch), or a changed stage (`dvc.lock`) |
| Provsnap | Normalized recipe, observed upstream state, transform versions | Time, machine, Python and `pyarrow` versions, batch size, request order, response layout, licensing | Replay in the gate; two stores for `exact`; live evidence otherwise |

The snapshot ID serves those who cite it to say what data a model saw, and those who must check that claim later.
For them, the useful property is that two runs over the same data give the same ID, and that a different ID always comes from a different recipe, upstream state, or set of transform versions.

## Considered Options

1. State the function for every source, and test what can be tested locally (chosen).
2. Scope the criterion to `exact` sources only.
3. Our first design's promise, unchanged.

## Decision Outcome

We chose option 1.
It states a claim that provsnap can keep for every source, because it makes the ID a function of the observed upstream state rather than of upstream standing still.
The replay criterion tests that claim locally and in the gate, which option 3 cannot do and option 2 does only for one tier.
Moving licensing out of `content` keeps a registry correction from changing the ID of byte-identical data.

### Rules

- `snapshot_id` is the SHA-256 of the RFC 8785 text of `content` ([ADR 0018](0018-canonical-json-and-number-domain.md)).
- `content` is a pure function of three inputs: the normalized recipe, the upstream state that the run observed, and the versions of the transforms that ran.
- `content` does not depend on the time, the machine, the Python or `pyarrow` version, the batch size, the order of requests, or the byte layout of a response.
- To that end, `content` holds no run timestamp, URL, host, path, tool version, batch size, or value derived from the clock, and only pinned artifacts appear in it ([ADR 0017](0017-lock-in-three-parts.md)).
  Every array in `content` is sorted by a key that the specification names.
- The license assessment sits outside `content`, so a registry correction changes `licensing_id` and leaves `snapshot_id` alone.
  A derivation that filters by license names the license root that it used as an input ([ADR 0027](0027-derivation-records.md)).
  A selection restricted by license label is the exception: its normalized selection names the registry version it was resolved against, so for that lock the registry version is part of the normalized recipe ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
- Three criteria test the claim:
    1. Replay: a `lock` run fed from recorded inputs, through a fixture transport or a bundle of raw upstream bytes, writes byte-identical `content` on Python 3.12 to 3.15 and in the lowest-dependency environment.
       This test runs in the local gate ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
    2. Exact tier: two fresh stores that lock the same recipe against the same `exact` release, or the same pinned PubChem assay versions, get the same snapshot ID.
       This test runs against a small release served by a local test server, and a run against a live ChEMBL release gives one-time evidence.
    3. Non-exact tiers: two live runs within one upstream state, such as one RCSB `update_id` or two PubChem runs minutes apart, get the same snapshot ID, or `diff` attributes every difference to named records.
       That comparison is evidence for a milestone review, not a gate.
- In an exit criterion, a "second machine" means a fresh `$PROVSNAP_HOME`, a different Python minor version, and no network ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).

### Consequences

- Good: the replay criterion tests the claim that provsnap itself can make, and the other two criteria state what upstream allows.
- Good: the golden-ID task compares the IDs that every test environment computes for the same fixtures, so an environment that differs fails the gate ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)).
- Good: a license registry correction gives a new `licensing_id` and the same `snapshot_id`, so a paper's citation of the data stays valid.
- Bad: a selection restricted by license label is the exception, and a registry correction gives it a new snapshot ID.
- Neutral: for a record set whose tier is not `exact`, two runs that observe different upstream states get different IDs.
  That is a fact about upstream, not a failure of determinism ([ADR 0026](0026-as-of-tiers.md)).
- Neutral: these three criteria replace our first design's acceptance criteria on equal IDs across machines and across runs.
- Bad: the claim no longer promises equal IDs for two live runs a week apart on a drifting source, which a reader of the first design might have expected.
- Bad: macOS joins the replay criterion only when its tests are turned on, and the comparison of Linux with macOS waits until then.
- Risk: a dependency upgrade could change a value that enters `content`, for example through a parser that reads a number differently.
  The golden-ID task runs in the lowest-dependency environment and in every supported Python, so such a change at the lowest or the locked versions fails the gate.
  A change at a version between them is not caught yet (see Open Questions).

### Confirmation

- `pixi run golden-ids`, part of the local gate, builds the golden lock from the recorded fixtures in `tests/golden/fixtures/` in `py312`, `py313`, `py314`, `py315`, and `py312-min`, and fails unless all five give the same bytes and the committed IDs in `tests/golden/golden-ids.json`.
- `tests/golden/test_golden_ids.py` checks, in each environment, that provsnap reproduces the committed IDs and that the independent verifier builds the same `content` and `licensing`.
- Property tests in `tests/property/` already shuffle the order of records, IDs, and recipe entries and expect one result.
  The tests that vary the batch size and set a fake clock to two dates need a full `lock` run, so they land with the fetch planner.
- The purity guard keeps the pure core from touching the network, the disk, or the clock, and the Unicode-table guard keeps it from reading the interpreter's Unicode database; `tests/unit/test_guard_purity.py` and `tests/unit/test_guard_unicode_tables.py` test the guards themselves ([ADR 0045](0045-test-guards.md)).
- The exact-tier criterion lands with the local test server for releases, and the live evidence for the non-exact tiers is gathered for a milestone review ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).

## Pros and Cons of the Options

### State the Function for Every Source, and Test What Can Be Tested Locally

Name the three inputs and what must not matter, and test with replay, two stores, and live evidence.

- Good, because the claim holds for every source, including drifting ones.
- Good, because the main test runs locally, with no network, in every environment.
- Good, because every ID difference has a stated cause: different recipe, different upstream state, or different transform versions.
- Bad, because the live criterion for non-exact tiers is evidence, not a gate.
- Bad, because the statement is longer and harder to say in one sentence than "same recipe, same ID".

### Scope the Criterion to `exact` Sources Only

Promise equal IDs only for sources with archived releases, and say nothing about the rest.

- Good, because the promise is simple and can be tested end to end.
- Bad, because most PDB record sets, and every PubChem API record set except pinned assay rows, would have no stated property at all.
- Bad, because the same rules apply to every source, and leaving most of them out of the claim hides that.

### Our First Design's Promise, Unchanged

Two machines that lock the same recipe against the same upstream state get the same ID, tested on Linux and macOS.

- Good, because it is the strongest-sounding promise.
- Bad, because with volatile response bytes in `content`, the comparison of two stores would fail for RCSB and PubChem by construction.
- Bad, because "the same upstream state" cannot be arranged in a test for a rolling source.
- Bad, because macOS is not yet tested, so the test could not run.

## Open Questions and Further Research

- Which of our dependencies, such as `pyarrow` and the TOML and JSON layers, could change a value that enters `content` across versions inside our supported ranges?
  A systematic sweep of dependency versions against the golden fixtures, beyond the lowest and the locked versions, would find a dependency that leaks into the ID before users do (research priority: high).
- Does the replay criterion hold on macOS and on ARM Linux, which the gate does not yet run?
  Turning on macOS CI and adding the Linux-to-macOS comparison would answer it; until then macOS stays supported and unverified (research priority: medium).
- How should a user check a non-exact snapshot ID long after the upstream state has moved?
  Bundles answer it for users who keep bytes; we would study whether a third party, such as a journal, could hold bundles for cited locks without provsnap hosting anything (research priority: medium).
- Can the statement of the function be checked mechanically, for example by a guard that rejects any read of the clock or the environment on the path that builds `content`?
  The purity guard covers the core; a review of the shell that feeds it would show what remains unchecked (research priority: low).

## Related Decisions

- [ADR 0007](0007-supported-platforms-and-python-versions.md): Linux and macOS, Python 3.12 to 3.15, with macOS supported and unverified.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core, which does no network, disk, or clock access.
- [ADR 0017](0017-lock-in-three-parts.md): `content`, `licensing`, and `context`, and why licensing sits outside the snapshot ID.
- [ADR 0018](0018-canonical-json-and-number-domain.md): RFC 8785 and the number domain of `content`.
- [ADR 0019](0019-unicode-without-normalization.md): Unicode without normalization, so no rule depends on the interpreter's Unicode tables.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection, including the registry version of a label restriction.
- [ADR 0026](0026-as-of-tiers.md): the tiers that say which upstream states can be observed again.
- [ADR 0027](0027-derivation-records.md): transform versions, one of the three inputs of `content`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): exit criteria that can be checked locally, and the meaning of "second machine".
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem's pinned assay versions, which fall under the exact-tier criterion.

## References

1. [Command line and environment](https://docs.python.org/3/using/cmdline.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
2. [What's New In Python 3.7](https://docs.python.org/3/whatsnew/3.7.html).
   Python Software Foundation.
   Accessed 2026-11-28.
3. [Floating-Point Arithmetic: Issues and Limitations](https://docs.python.org/3/tutorial/floatingpoint.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
4. [unicodedata: Unicode Database (Python 3.12)](https://docs.python.org/3.12/library/unicodedata.html).
   Python Software Foundation, Python 3.12.16 documentation.
   Accessed 2026-11-28.
5. [unicodedata: Unicode Database (Python 3.15)](https://docs.python.org/3/library/unicodedata.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
6. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785).
   A.
   Rundgren, B.
   Jordan, S.
   Erdtman, IETF, June 2020.
   Accessed 2026-11-28.
7. [Definitions](https://reproducible-builds.org/docs/definition/).
   Reproducible Builds project.
   Accessed 2026-11-28.
8. [Specification of SOURCE_DATE_EPOCH](https://reproducible-builds.org/specs/source-date-epoch/).
   Reproducible Builds project, revision 1.1, 27 November 2017.
   Accessed 2026-11-28.
9. [Building](https://nix.dev/manual/nix/2.31/store/building).
   NixOS project, Nix 2.31.6 Reference Manual.
   Accessed 2026-11-28.
10. [Reproducibility and Replicability in Science](https://www.nationalacademies.org/read/25303/chapter/2).
    National Academies of Sciences, Engineering, and Medicine, The National Academies Press, 2019, doi:10.17226/25303.
    Accessed 2026-11-28.
