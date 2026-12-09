# ADR 0026: As-of Tiers and the Outcomes of Sync, Verify, and Diff

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

Each record set in a lock carries one as-of tier, `exact`, `membership`, `dated`, or `forward`, which states what the provider alone lets a later rebuild prove.
The tier belongs to the record set, not to the source, because one provider can hold record sets with different guarantees.
Alongside the tiers, `sync` follows one outcome table: a difference from local or bundled bytes is always an integrity failure, and a difference from upstream is an integrity failure for `exact` and drift for the other tiers.
`sync` never writes a lock.
We chose these rules so that a pipeline never proceeds on data that differs from its lock, and so that the lock says plainly what cannot be reproduced.

## Context and Problem Statement

Providers differ in how much of their past they keep.
ChEMBL archives numbered releases, so any release can be fetched again: its download site lists directories from `chembl_01` to `chembl_37`, the latest dated 2026-05-29 ([ChEMBL releases](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/)).
PubChem has no releases, and its APIs serve only the current state, with one exception, assays, described below.
That state keeps growing: its 2021 update paper reports that data from more than 100 new sources were added to PubChem over the two years it covers ([Kim et al. 2021](https://pmc.ncbi.nlm.nih.gov/articles/PMC7778930/)).
PubChem's bulk files carry a dump timestamp, and in our observation the National Center for Biotechnology Information (NCBI) rewrites them in place.
The bytes behind a past run cannot be fetched again, so a lock treats them as observed rather than pinned artifacts ([ADR 0035](0035-pubchem-fetch-paths.md)).
PubChem's assays are the exception: each carries a version and a revision, and PUG-REST serves past versions again.
Our probes on 2026-11-29 read six URLs, four past versions of two assays in three forms, again about seven hours later, and every one came back byte for byte ([ADR 0057](0057-pubchem-bioactivities.md)).
PubChem's concise tables and its bulk bioactivity file carry no version, and the concise table ignores a requested version.
The RCSB Protein Data Bank (RCSB PDB) lies between ChEMBL and PubChem.
The Worldwide Protein Data Bank (wwPDB) releases new and modified entries "Every Wednesday from 00:00 UTC" ([wwPDB policy](https://www.wwpdb.org/documentation/policy)).
Its versioned archive "contains all major versions of a PDB structure".
There, "Updates to atomic coordinates, polymer sequence, or chemical description in the coordinate file trigger a major version", and "Other changes to the metadata in the coordinate file are considered minor" ([wwPDB versioned archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site)).

Our probes of the RCSB services on 2026-11-27 showed where the PDB's guarantees end:

- Metadata is current-only.
  Entry `4HHB` reports a revision date of 2026-08-12, at version 4.3.
- A removed entry returns `null` from the GraphQL Data API and 404 from the REST endpoint.
  It survives only in the holdings files and as a file in the obsolete tree.
- Removal is routine.
  The archive holds 4,768 obsolete entries, 87 of them removed in 2026, and every removal since 2015 fell on a Wednesday.
- The versioned archive keeps one file per major version, the latest minor one, so a file pinned at an earlier minor version cannot be fetched again.
  For `4HHB` the archive held `v1-2`, `v2-0`, `v3-0`, and `v4-3`.
- BinaryCIF files carry no version, ETag, or `Last-Modified` header.

These findings mean that one source can hold record sets with different guarantees.

A second problem was the contract of `sync`, which our first design described in three conflicting ways: it failed on any hash mismatch, it never failed on an unexplained mismatch, and it wrote a lock.
A pipeline that runs `sync` and then trains a model must not go on with data that differs from the lock, and that design left the outcome open.

The field has not agreed on the words for the guarantees a rebuild can give.
The National Academies define reproducibility as "obtaining consistent computational results using the same input data, computational steps, methods, code, and conditions of analysis".
They define replicability as "obtaining consistent results across studies aimed at answering the same scientific question, each of which has obtained its own data" ([National Academies 2019](https://www.nationalacademies.org/read/25303/chapter/2)).
Barba found in a preprint that "different groups are using terminologies in utter contradiction with each other", and that one group "calls the minimum standard reproduce, while group 2 calls it replicate" ([Barba 2018](https://arxiv.org/abs/1802.03311)).
The terms that the Association for Computing Machinery (ACM) uses for its artifact badges swapped the meanings of "reproduced" and "replicated" in version 1.1 to match other usage.
In the National Academies' sense, a rebuild from a lock is a reproducibility claim: same inputs, same steps.
The tier says whether the provider still serves those same inputs.

## Decision Drivers

- A pipeline never proceeds on data that differs from its lock, and the exit code says why.
- The lock states, per record set, what a rebuild from upstream can prove, without overstating any record set.
- A weaker guarantee never excuses corruption of bytes we hold.
- Drift that upstream causes is reported as drift, with the changed records where we can name them.
- `sync`, `verify`, and `diff` have one stated contract each, with no case left open.
- The PDB's weekly release cannot be mixed into one run.

## Prior Art and Market

Data tools that pin by hash treat any difference as something to act on: Pooch raises an exception, and DVC marks the stage as changed.
Pooch "will check that its hash matches the one in the registry", and "If the hash doesn't match, an exception is raised to warn of possible file corruption" ([Pooch](https://www.fatiando.org/pooch/latest/hashes.html)).
DVC (Data Version Control) records hashes in `dvc.lock` to "detect when stage definitions, or their dependencies have changed" ([DVC documentation](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files)).
Both tools assume that the bytes behind a pin can be fetched again, which is true for a file that someone keeps and false for a rolling API.
A hash mismatch against a rolling source is not corruption, and a tool that treats it as corruption fails whenever the source moves, which can teach users to ignore failures.

Databases that keep their history can answer an as-of question exactly: the `FOR SYSTEM_TIME AS OF` clause of SQL:2011 and Datomic's `as-of` filter read a past state from the database's own record ([Kulkarni and Michels 2012](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/), [Datomic filters](https://docs.datomic.com/reference/filters.html)).
The providers we use offer such a record only in part, and the tier records which part.

| Provider and record set | How the provider versions it | Can a rebuild from upstream reproduce it? | Tier |
| --- | --- | --- | --- |
| ChEMBL release, through a query | Numbered releases, archived for download | Yes, from the archived release | `exact` |
| RCSB PDB mmCIF files from the versioned archive | Every major version kept; only the latest minor version | The set of entries and each major version, not an earlier minor version | `membership` |
| RCSB PDB BinaryCIF files | No version, ETag, or `Last-Modified` | No: current bytes only | `forward` |
| RCSB PDB `entries`, `polymer_entities`, `ligands` | Current-only metadata, weekly releases | No: current state only | `forward` |
| PubChem annotations and compounds through its APIs | Continuous updates, no releases | No: current state only | `forward` |
| PubChem assay rows at a pinned version and revision | Versioned assays, past versions served again | Yes, for deposited fields, as far as our repeat reads show | `exact` |
| PubChem compounds from bulk files | Dated dumps, rewritten in place | Only from bytes that were kept | `dated` at best |
| PubChem summary rows from the bulk bioactivity file | One file, rewritten in place | Only from bytes that were kept | `dated` at best |

Hugging Face datasets let a user pin a `revision`, a "tag name, or branch name, or commit hash" ([Hugging Face docs](https://huggingface.co/docs/datasets/loading)), and a commit hash gives an `exact` guarantee for data that someone has already published as files.
Our users start one step earlier, from the public databases themselves, where most record sets are not `exact`.

The tier of each of those record sets tells model developers and benchmark builders whether a test set can be rebuilt next year, and tells reviewers whether a mismatch means corruption or a moving source.

## Considered Options

1. A tier per record set, with one outcome table for `sync` and stated contracts for `verify` and `diff` (chosen).
2. One tier per source, with softer wording.

## Decision Outcome

We chose option 1.
The RCSB PDB alone holds record sets with two different guarantees, so one tier per source would overstate some of them.
A tier per record set is the smallest change that lets the lock state what cannot be reproduced.
The outcome table meets the first and third drivers: bytes we hold must match whatever the tier, and a difference from upstream stops a pipeline with either exit 4 or exit 5, never with success.

### Rules

- Each record set in a lock carries one as-of tier, which states what the provider alone lets a later rebuild prove:
    - `exact`: upstream archives the inputs under a stable name, and anyone can rebuild from the lock alone.
    - `membership`: the set of records at the pin can be reconstructed, and file content is pinned to a major version.
    - `dated`: the inputs carry a date and upstream serves only the newest, so a rebuild needs bytes that were kept.
    - `forward`: the data rolls with no releases, so the lock detects drift and cannot rebuild the past.
- The tier belongs to the record set, not to the source.
- `sync` follows this outcome table, with the exit codes of [ADR 0013](0013-exit-codes-and-error-model.md):

    | Bytes came from | Tier | Root matches | Root differs |
    | --- | --- | --- | --- |
    | The local store or a bundle | Any | Rebuilt | Integrity failure, exit 4 |
    | Upstream | `exact` | Rebuilt | Integrity failure, exit 4 |
    | Upstream | `membership`, `dated`, or `forward` | Rebuilt | Drift, exit 5 |
    | Upstream, needed but offline or failing | Any | Not applicable | Upstream failure, exit 6 |

- On drift, the report lists the changed records when the old index is available, and counts otherwise.
  Nothing is registered under the lock's snapshot ID.
- `sync` never writes a lock.
  Capturing a new upstream state is the job of `lock`.
- `verify` reports what is absent separately from what does not match, and exits 0 only when everything the lock names is present and matches.
- `diff` on two bare locks reports whether their record sets are equal.
  Record-level output needs the index of both locks ([ADR 0023](0023-record-set-root-merkle-tree.md)).
- For the RCSB PDB, mmCIF files from the versioned archive are `membership`, BinaryCIF files are `forward`, and the `entries`, `polymer_entities`, and `ligands` record sets are `forward`.
- An entry that was public at `as_of` and has been removed since is listed as missing with the reason `removed` ([ADR 0024](0024-selection-recorded-in-the-lock.md)), and the report counts it.
- The RCSB adapter reads the archive's update ID at the start and at the end of a run, and fails if it changed.
  A run that spans a weekly release would otherwise mix two releases.
- ChEMBL record sets are `exact`, under the query rules of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md).
- PubChem record sets fetched through its APIs are `forward`, and PubChem compounds read from bulk files are `dated` at best ([ADR 0035](0035-pubchem-fetch-paths.md)).
- The exception is PubChem assay rows read at a pinned assay version and revision: their record set may claim `exact` for its deposited fields once a repeat read shows that a past version comes back byte for byte ([ADR 0057](0057-pubchem-bioactivities.md)).
  Our repeat reads of 2026-11-29 showed this, on one day's evidence.
- PubChem's summary rows from the bulk bioactivity file are `dated` at best.

### Consequences

- Good: a lock says which of its record sets upstream can rebuild and which can only show drift.
- Good: a difference from local or bundled bytes is an integrity failure whatever the tier, so a weaker tier never excuses corruption.
- Good: a tier describes the provider alone.
  With the bytes in hand, from the user's store or a bundle ([ADR 0038](0038-bundle-verification.md)), any record set rebuilds exactly.
- Good: a pipeline that runs `sync` before training stops with a nonzero exit on any difference, and the code says whether the cause is corruption (4), drift (5), or an unavailable upstream (6).
- Good: two acceptance criteria are worded to match.
  A PDB lock of 1,000 entries, run again while the update ID is unchanged, reproduces every file and record hash.
  A PDB recipe with a past `as_of` and a closed window selects the same entry IDs on any later day, and lists the entries removed since as missing.
- Good: PubChem's pinned assay rows join ChEMBL as record sets that upstream can rebuild, so a bioactivity dataset drawn from PubChem need not depend on kept bytes.
- Bad: most record sets from the PDB, and every PubChem API record set except pinned assay rows, are `forward`, so a user who wants to rebuild them later must keep the bytes, in the store or a bundle.
- Risk: PubChem states no promise to keep serving past assay versions, and our evidence covers one day and two assays; a repeat-read check over later days would report a change.
- Bad: the metadata of an entry removed after `as_of` cannot come from the Data API, so the entry is listed as missing, not rebuilt.
- Bad: a run fails when it spans the PDB's weekly release, and must be started again.
- Neutral: the tier is part of `content`, so correcting a tier that was declared wrongly gives the same data a new snapshot ID, while its record hashes and roots stay the same.
- Risk: a provider could change its archiving policy, for example by pruning old ChEMBL releases or adding version headers to BinaryCIF, which would make a declared tier too strong or too weak.
  We would notice through the contract tests that replay recorded responses, and the change would be made by decision record.

### Confirmation

- No `sync`, `verify`, or `diff` command exists yet, so nothing checks the outcome table today.
- A scenario test for each cell of the table, through a fixture adapter whose tier can be switched, will check it when `verify` and `sync` land ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- An RCSB contract test will replay the recorded responses for a removed entry when the RCSB adapter lands.
- A repeat-read check of past PubChem assay versions guards the `exact` claim for pinned assay rows ([ADR 0057](0057-pubchem-bioactivities.md)).
- The lock model already limits a record set's tier to the four names.
  The draft specification also proposes, pending approval, that a derived record set takes the weakest tier of its inputs; `tests/unit/core/test_derivation.py` and the blind verifier in `tests/oracle/` check that draft rule.
- `tests/unit/core/test_diffing.py` covers the record-level diff core that `diff` will use.

## Pros and Cons of the Options

### A Tier Per Record Set, with One Outcome Table

Each record set states its own tier, and `sync`, `verify`, and `diff` follow stated contracts.

- Good, because no record set's guarantee is overstated.
- Good, because the outcome of every combination of byte origin, tier, and match is fixed, with an exit code.
- Good, because corruption and drift can never be confused.
- Bad, because adapters must declare a tier per record set and keep the declaration true as providers change.
- Bad, because a lock with mixed tiers is harder to explain in one sentence.

### One Tier Per Source, with Softer Wording

Each source has one tier, and the documentation says that some record sets may not rebuild exactly.

- Good, because it is simpler to declare and to explain.
- Bad, because the RCSB PDB alone has record sets with two guarantees, so one tier overstates some of them.
- Bad, because softer wording leaves the outcome of `sync` on a mismatch open, which is the case a training pipeline must not get wrong.

## Open Questions and Further Research

- Which minor version of a PDB entry was current on a past date?
  The versioned archive keeps only the latest minor version of each major version, and we have found nothing upstream that says which minor version was current on a given day.
  An answer, from the wwPDB or from the revision history in each mmCIF file, would let `membership` locks state their minor version exactly (research priority: high).
- Can `forward` record sets be made rebuildable by an independent archive, such as a community mirror of PubChem or PDB metadata snapshots, without provsnap hosting anything?
  A survey of existing public mirrors and their retention, and a conversation with the providers, would show whether a stronger tier is possible for common selections (research priority: high).
- How often does drift actually occur for typical `forward` selections, and how much of it is metadata that users do not care about?
  We would measure weekly drift for a sample of PDB and PubChem locks over several months, which also tells us whether the drift report needs a way to ignore named columns (research priority: medium).
- Do past PubChem assay versions stay byte-stable across days, PubChem releases, and changes of its serializer?
  The `exact` claim for pinned assay rows rests on reads seven hours apart on one day; a scheduled reread of the same URLs would strengthen it (research priority: high).
- How does a later failed repeat read of a past PubChem assay version affect new locks and existing ones?
  Under the outcome table, an `exact` record set whose root differs from upstream is an integrity failure, and the tier is part of `content`, so an existing lock cannot change its tier.
  No rule yet says what a lock made after such a change may claim ([ADR 0057](0057-pubchem-bioactivities.md)) (research priority: medium).
- What does `sync` report when a selection restricted by license label names a registry version other than the one installed?
  A different registry can select different records, which the outcome table would show as drift although upstream did not move ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
  A rule that `sync` either uses the recorded registry version or stops with a typed error would settle it (research priority: medium).
- Is `exact` safe for ChEMBL for as long as users need, given that ChEMBL keeps old releases on its download site and states no retention policy that we have found?
  We would ask EMBL-EBI about retention and checksums, since `exact` depends on it (research priority: medium).
- Do users read "reproducible" the way the National Academies define it, and do they understand the tier names?
  A short user study with lock readers would tell us whether the names `membership` and `forward` need plainer labels in reports (research priority: low).

## Related Decisions

- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes 4, 5, and 6 that the outcome table uses.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set root and the index that record-level diffs need.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): removed entries listed in `missing` with the reason `removed`.
- [ADR 0025](0025-date-window-semantics.md): `as_of` pins and the closed windows of the PDB criterion.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem API and bulk paths and their tiers.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the query rules under which ChEMBL record sets are `exact`.
- [ADR 0038](0038-bundle-verification.md): bundles, the bytes with which any tier rebuilds exactly.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem's pinned assay versions, and the bulk bioactivity file.

## References

1. [Index of /pub/databases/chembl/ChEMBLdb/releases](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/).
   EMBL-EBI, ChEMBL download site.
   Accessed 2026-11-28.
2. [PubChem in 2021: new data content and improved web interfaces](https://pmc.ncbi.nlm.nih.gov/articles/PMC7778930/).
   Sunghwan Kim et al., Nucleic Acids Research 49(D1), 2021, doi:10.1093/nar/gkaa971.
   Accessed 2026-11-28.
3. [wwPDB Deposition Policies and wwPDB Biocuration Procedures](https://www.wwpdb.org/documentation/policy).
   Worldwide Protein Data Bank, Section A, version 5.6, October 2026.
   Accessed 2026-11-28.
4. [PDB Versioned Archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site).
   Worldwide Protein Data Bank.
   Accessed 2026-11-28.
5. [Reproducibility and Replicability in Science](https://www.nationalacademies.org/read/25303/chapter/2).
   National Academies of Sciences, Engineering, and Medicine, The National Academies Press, 2019, doi:10.17226/25303.
   Accessed 2026-11-28.
6. [Terminologies for Reproducible Research](https://arxiv.org/abs/1802.03311).
   Lorena A.
   Barba, arXiv:1802.03311 (preprint), 2018.
   Accessed 2026-11-28.
7. [Hashes: Calculating and bypassing](https://www.fatiando.org/pooch/latest/hashes.html).
   Fatiando a Terra, Pooch 1.9.0.
   Accessed 2026-11-28.
8. [dvc.yaml Files](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files).
   DVC documentation.
   Accessed 2026-11-28.
9. [Temporal Features in SQL:2011](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/).
   Krishna Kulkarni and Jan-Eike Michels, SIGMOD Record 41(3), September 2012, doi:10.1145/2380776.2380786.
   Accessed 2026-11-28.
10. [Database Filters](https://docs.datomic.com/reference/filters.html).
    Datomic documentation.
    Accessed 2026-11-28.
11. [Load](https://huggingface.co/docs/datasets/loading).
    Hugging Face, Datasets documentation v5.2.0.
    Accessed 2026-11-28.
