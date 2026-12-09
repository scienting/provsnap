# ADR 0091: The Shipped License Registry Holds the PDB's CC0 Rule and the Fixture's Rules, and Every Record Has One License Key Until an Adapter Supplies Keys

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

The engine milestone, M3a, ships provsnap's first license registry, `provsnap/licenses/registry.toml`, which every run reads once and whose version and digest the lock records.
It holds `CC0-1.0`, one rule for each record set of the RCSB PDB that assigns `CC0-1.0` and cites RCSB's usage policy, and one rule for each of the fixture adapter's record sets that assigns `CC0-1.0` and cites the fixture data's own dedication.
No record set in it declares a key column, so every record has one license key, the empty key, and gets its record set's one rule; a plugin's records get no rule and stay unverified.
The PDB's rule in this milestone, the registry as cited data, the one rule of a record set without key columns, the tagging step as the only writer of `_license`, and the unverified records of plugins transcribe decisions we have made.
The registry's place and loading, the facts it gives `CC0-1.0`, the date of the PDB's rule, the fixture's rules, the one key per record, and the treatment of a registry that declares key columns are proposed.
So are the rule IDs that the tagging step alone writes beside each license in `_license_rule`, the shipped registry having no rule for a plugin, and `lock` exiting 0 whatever the verdict.
None of these is approved yet, and we approve or change them with the engine milestone's batch of records.
We chose this because the first locks that provsnap writes must carry valid license columns, and because a lock of the fixture should show the whole tagging path, an `ok` verdict included.

## Context and Problem Statement

[ADR 0030](0030-license-engine.md) made license facts and the rules that assign a license to each record "data in a registry that ships with provsnap, not code".
Every rule cites the provider statement it rests on, `statement_url`, and the date someone last read it, `checked_on`, and "A record set with no key column has one rule for all its records".
`_license` is a non-nullable column, "written only by the tagging step", and a lock that lists an unverified license is never `ok`.
Our milestone plan moved the tagging step and the CC0 rule for the PDB into the engine milestone, so that the locks of the first milestones that write locks carry valid license columns rather than waiting for the license commands.

[ADR 0030](0030-license-engine.md) records what RCSB's usage policy said when we read it on 2026-11-28.
PDB archive files are "available under the CC0 1.0 Universal (CC0 1.0) Public Domain Dedication", and data from RCSB's application programming interfaces are under the same license ([RCSB PDB, usage policy](https://www.rcsb.org/pages/usage-policy)).
The PDB's rule in this milestone rests on that reading, not on a new one.
The deed of CC0 1.0 says that a user "can copy, modify, distribute and perform the work, even for commercial purposes, all without asking permission" ([Creative Commons, CC0 1.0 deed](https://creativecommons.org/publicdomain/zero/1.0/)), and SPDX names it `CC0-1.0`, "Creative Commons Zero v1.0 Universal" ([SPDX, CC0-1.0](https://spdx.org/licenses/CC0-1.0.html)).

The lock specification's section "`licensing`" fixes how a registry gives a record its license.
A record set "may declare no key column; it then has at most one rule, which matches every key".
A record with no key gets `LicenseRef-provsnap-unverified`, and so does every record of a record set that has no rule.
Each record set's entry counts its records by license, and the counts sum to its `records`, with `{}` for an empty record set.
The adapter gives each record its keys, and "The adapter's decision record says where the keys come from"; no adapter of this milestone supplies any.

The engine milestone also ships a fixture adapter whose data are written for provsnap and dedicated to the public domain ([ADR 0085](0085-fixture-adapter.md)).
Without a rule, every fixture record would be unverified, and every lock of the fixture blocked, so no end-to-end test would show the `ok` path.
And [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) says that a plugin's records "are unverified unless the built-in license registry has rules for that source", with no user overlay of the registry in 0.1.

So the question this record answers is what the registry that provsnap ships holds in this milestone, how a run loads it, and which key each record carries while no adapter supplies keys.

## Decision Drivers

- Every rule cites a statement that someone read, with the date they read it.
- No rule matches more than its author read, and an unknown license is never read as permission.
- The first locks that provsnap writes carry valid license columns and a verdict.
- The exit criterion's lock shows the whole tagging path, an `ok` verdict included, while the unverified path is still tested.
- A plugin can never license its own records.
- A defect in what provsnap ships exits 1, never as the user's error.

## Prior Art and Market

Package and data ecosystems attach licenses to what they ship in several ways, at the level of a file, a package, or a dataset.

- **Debian's machine-readable `debian/copyright`:** the `License` field of a `Files` stanza "gives the licensing terms for the files listed in the `Files` field for this stanza".
  "The last stanza that matches a particular file applies to it", so "More general stanzas should therefore be given first" ([Debian, copyright format 1.0](https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/)).
- **REUSE 3.3:** "Each `[[annotations]]` table represents an association of Licensing Information to zero or more Covered Files", and a `precedence` member decides between an annotation and information closer to the file ([REUSE specification 3.3](https://reuse.software/spec-3.3/)).
- **`cargo-deny`:** its `allow` list holds "The licenses that are explicitly allowed", and a `clarify` entry assigns the SPDX expression of a crate by hand.
  Its `license-files` are "checked to ensure the license expression still applies to a version of the crate", each with "An opaque hash calculated from the file contents" ([`cargo-deny`, licenses configuration](https://embarkstudios.github.io/cargo-deny/checks/licenses/cfg.html)).
- **Frictionless Data Package, version 2:** `licenses` lists "The license(s) under which the package is provided", each with a `name` or a `path`, for the package as a whole ([Data Package](https://datapackage.org/standard/data-package/)).
- **Hugging Face dataset cards:** the card's metadata holds a `license`, "any valid license identifier", which its author sets ([Hugging Face, dataset cards](https://huggingface.co/docs/hub/datasets-cards)).

| Tool | What carries a license | How a rule is chosen | How a claim is checked again |
| --- | --- | --- | --- |
| Debian `debian/copyright` | Files, by pattern | The last matching stanza | Not covered by the page we read |
| REUSE 3.3 | Files, by path | A stated precedence | Not covered by the page we read |
| `cargo-deny` | A crate | One clarification per crate | A hash of the license files |
| Frictionless Data Package | The package | One list for the package | Not covered by the page we read |
| Hugging Face dataset cards | The dataset | One field for the dataset | Not covered by the page we read |
| Provsnap | Each record | The one rule whose keys equal the record's; overlap is refused | A cited statement and the date it was read |

Provsnap assigns a license to each record rather than to a file or a dataset, because one PubChem record can rest on several sources' terms ([ADR 0030](0030-license-engine.md)).
Where Debian picks the last matching stanza, provsnap refuses a registry in which two rules of one record set can match one key, so no order decides.
The hash of a license file in `cargo-deny` and the date in `checked_on` serve one purpose: a claim that someone checked stays tied to what they read.
The people who care are researchers and companies who redistribute what provsnap fetched, and data publishers, whose terms each rule restates.

## Considered Options

1. Rules for the PDB's record sets and for both of the fixture's record sets, each assigning `CC0-1.0`, with one empty key per record (chosen).
2. No rule for the fixture, so every fixture record is unverified.
3. A rule for `fixture.items` only.
4. A protocol through which adapters supply keys, built now.

Options 2 to 4 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
The PDB's rules carry out the plan that put the CC0 rule in this milestone, each citing RCSB's own statement as [ADR 0030](0030-license-engine.md) records it.
The fixture's rules let the exit criterion's lock show tagging, counting, and an `ok` verdict end to end, while tests of the unverified path give the engine a registry of their own.
One empty key per record is what the lock specification's rule for a record set without key columns needs, and it needs no part of the adapter protocol that no adapter of this milestone would use.
A registry that declared key columns for a record set of the run could not be honored without keys, so it is a defect in what provsnap ships until an adapter that supplies keys arrives.

### Rules

#### Rules We Have Decided

- The license registry is data that ships with provsnap, not code; every rule cites `statement_url` and `checked_on` ([ADR 0030](0030-license-engine.md)).
- The engine milestone tags records with licenses, and the registry it ships has the PDB's rule: each record set of the RCSB PDB, `rcsb.entries`, `rcsb.polymer_entities`, `rcsb.ligands`, and `rcsb.files`, gets one rule that assigns `CC0-1.0`, with no key column, citing `https://www.rcsb.org/pages/usage-policy` and the date it was read.
- A record set with no key column has one rule for all its records ([ADR 0030](0030-license-engine.md)).
- `_license` is a non-nullable column, written only by the tagging step ([ADR 0030](0030-license-engine.md)).
- A plugin's records are unverified unless the built-in registry has rules for its source, and there is no user overlay of the registry in 0.1 ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- A shipped registry that fails to load is a defect in what provsnap ships, an internal error, exit 1 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- The lock's `licensing.registry` records the registry's version and the SHA-256 of its bytes as the engine loaded them.
  Each record set's licensing entry holds its license root and its counts by license, which sum to its `records`, and `{}` for an empty record set.
  The verdict is computed in the lock specification's one mode, for redistribution of the whole set as one merged dataset.
- A lock that lists an unverified license carries the reason `unverified`, so its verdict is never `ok` ([ADR 0030](0030-license-engine.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The registry's place and loading.**
  The registry is `provsnap/licenses/registry.toml` in the package.
  A run reads its bytes once, before it opens the store, and hands them to the tagging step, which reads them with the core's registry reader; so the tests of tagging give it registries of their own.
- **The facts of `CC0-1.0`:** `redistribution` and `commercial_use` are `allowed`, and `share_alike` and `attribution` are `not_required`, as the CC0 1.0 deed states.
- **The date of the PDB's rule.**
  Its `checked_on` is 2026-11-28, the date on which [ADR 0030](0030-license-engine.md) records reading RCSB's policy, and it rests on the wording that ADR 0030 quotes.
  No request goes to RCSB to read the policy again for this milestone.
- **The fixture's rules.**
  Each of the fixture adapter's record sets, `fixture.items` and `fixture.notes`, gets one rule that assigns `CC0-1.0`, with no key column ([ADR 0085](0085-fixture-adapter.md)).
  Each cites the fixture data's `README.md` at its path in the repository on `main`, which dedicates the data to the public domain, with the date it was written.
  That address resolves once the batch that holds it reaches `main`; meanwhile the `README.md` in the package says the same.
  Tests of the unverified path give the tagging step a registry of their own.
- **One key per record.**
  In this milestone every record has one license key, the empty key `{}`, because no record set of the shipped registry declares a key column; the one rule of its record set matches it.
  A shipped registry that declares key columns for a record set of the run is a defect in what provsnap ships, an internal error, exit 1.
  That holds until an adapter that supplies keys arrives with the PubChem milestones.
- **The rule IDs beside the license.**
  The tagging step writes each record's `_license_rule`, the sorted IDs of the rules that its assignment matched, beside `_license`, and only that step writes either column ([ADR 0086](0086-record-set-tables.md)).
- **No rule for a plugin.**
  The shipped registry has no rule for any record set of a plugin, so every record of a plugin is `LicenseRef-provsnap-unverified`, and a lock that holds one carries the reason `unverified`.
- **The verdict does not stop `lock`**, which records it, prints it with its reason codes, and exits 0 ([ADR 0090](0090-command-line-interface-and-python-api.md)).

### Consequences

- Good: every lock that the engine milestone writes carries a license for each record and a verdict, from a rule that cites the provider's own statement.
- Good: the exit criterion's lock of the fixture is `ok`, so the end-to-end test covers tagging, counting, and the verdict, while a test registry covers the unverified path.
- Good: a plugin cannot license its own records, and its records keep any lock that holds them from being `ok`.
- Good: a registry that provsnap ships broken, or with key columns that no adapter can fill, fails as provsnap's defect with exit 1, never as the user's error.
- Bad: the fixture's rule cites an address that resolves only once the batch reaches `main`, so until then a reader follows the package's `README.md` instead.
- Bad: the RCSB rule rests on a policy that RCSB can change; the date it was read shows its age, and the check of stale dates that [ADR 0030](0030-license-engine.md) plans does not exist yet.
- Neutral: the registry holds one license, so its verdict table is trivial until the PubChem and ChEMBL milestones add licenses.
- Risk: the four RCSB record sets that the rules name must match the names that the RCSB adapter declares; a name that differs would leave that record set unverified, which the RCSB adapter's tests of tagging would show.

### Confirmation

The engine milestone's tests check these rules on `dev`, those proposed for approval among them.

- `tests/unit/test_registry.py` is to check, through the core's `read_registry` and `assign_license`, that the shipped registry loads, that each RCSB record set gets `CC0-1.0` by its rule, and that each of the fixture's record sets does too.
- `tests/unit/engine/test_tagging.py` is to check, on registries of its own, that a record set with no rule is tagged `LicenseRef-provsnap-unverified` and the verdict carries `unverified`.
  It is also to check that a registry with a key column for a record set of the run exits 1.
- The tests of the pipeline, in `tests/unit/engine/test_locking.py`, are to check the lock of the exit criterion's recipe.
  For every record set, the counts by license are to sum to `records`, equal the row count of the table, and equal the counts of its `_license` column.
- A test with a plugin, installed on a temporary import path, is to check that the plugin's records are unverified in the lock's counts.
- The core's registry reader refuses a rule that lacks `statement_url` or `checked_on`, as the lock specification requires, so the shipped registry's test of loading covers every rule's citation; nothing checks yet whether a rule's date is stale.
- The milestone's review package shows the plugin's test failing when tagging gives the record sets of a plugin the fixture's rule.

## Pros and Cons of the Options

### Rules for the PDB and Both Fixture Record Sets, One Empty Key Per Record

The rules above.

- Good, because every lock of the milestone is tagged from cited rules, and the fixture's lock shows the `ok` path end to end.
- Good, because no part of the adapter protocol is built before an adapter needs it.
- Bad, because the fixture's citation resolves only once the batch reaches `main`.

### No Rule for the Fixture

Every fixture record is unverified.

- Good, because the registry would hold only rules that cite a provider.
- Bad, because every fixture lock would be blocked, and no end-to-end test would show an `ok` verdict.

### A Rule for `fixture.items` Only

One fixture record set is licensed and the other is unverified.

- Good, because one lock would show both paths.
- Bad, because the exit criterion's lock would show a blocked verdict, which reads like a failure, and a test registry covers the unverified path anyway.

### Keys Supplied by Adapters Now

The adapter protocol gains a way for an adapter to give each record its keys.

- Good, because the PubChem milestones would find the protocol ready.
- Bad, because no adapter of this milestone would use it, so it would be designed without a user, while the protocol is still provisional and can gain it later.

## Open Questions and Further Research

- How should an adapter supply each record's keys, and where does the key protocol live?
  The PubChem API milestone needs keys for its annotations ([ADR 0030](0030-license-engine.md)); writing that adapter will show whether keys belong in the output of `normalize` or in a column (research priority: medium).
- What address should a rule cite for data that provsnap itself dedicates, such as the fixture's, before it reaches `main`?
  A stable address for the project's documentation would serve, and the documentation milestone could provide one (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0006](0006-data-is-never-apache-licensed.md): data files are never Apache-2.0, which the fixture's dedication follows.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 1 for a defect in what provsnap ships.
- [ADR 0026](0026-as-of-tiers.md): the RCSB PDB's record sets.
- [ADR 0030](0030-license-engine.md): the license engine, its registry, its rules, and the reading of RCSB's policy that the PDB's rule cites.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): plugin records unverified, and no user overlay in 0.1.
- [ADR 0085](0085-fixture-adapter.md): the fixture adapter and its data's dedication.
- [ADR 0086](0086-record-set-tables.md): the table columns `_license` and `_license_rule`.
- [ADR 0089](0089-a-run-of-the-engine.md): the run that loads the registry.
- [ADR 0090](0090-command-line-interface-and-python-api.md): how `lock` prints the verdict, and its exit code.

## References

1. [RCSB PDB: Usage Policies](https://www.rcsb.org/pages/usage-policy).
   RCSB Protein Data Bank, no date on the page.
   Accessed 2026-11-28, as [ADR 0030](0030-license-engine.md) records.
2. [CC0 1.0 Universal deed](https://creativecommons.org/publicdomain/zero/1.0/).
   Creative Commons.
   Accessed 2026-12-07.
3. [Creative Commons Zero v1.0 Universal](https://spdx.org/licenses/CC0-1.0.html).
   SPDX project, SPDX License List.
   Accessed 2026-12-07.
4. [Machine-readable `debian/copyright` file, version 1.0](https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/).
   Debian project.
   Accessed 2026-12-07.
5. [REUSE Specification, version 3.3](https://reuse.software/spec-3.3/).
   REUSE project, 2024-11-14.
   Accessed 2026-12-07.
6. [Licenses configuration](https://embarkstudios.github.io/cargo-deny/checks/licenses/cfg.html).
   Embark Studios, `cargo-deny` documentation.
   Accessed 2026-12-07.
7. [Data Package](https://datapackage.org/standard/data-package/).
   Frictionless Data, Data Package version 2.
   Accessed 2026-12-07.
8. [Dataset Cards](https://huggingface.co/docs/hub/datasets-cards).
   Hugging Face, Hub documentation.
   Accessed 2026-12-07.
