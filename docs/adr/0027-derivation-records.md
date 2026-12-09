# ADR 0027: Derivation Records

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

Every record set names, in the hashed `content`, the transform that made it, with its version, parameters, seed, and outside tools.
A record set computed from listed inputs names them as typed references of the form `{"kind": …, "digest": "sha256:…"}`.
A derived lock names its parent locks by snapshot ID, each transform declares whether it recomputes `exact` or `pinned`, and a provsnap release re-derives only the transform versions that it ships.
PubChem annotations follow the same rule: parsers written per source and heading, and the merge of annotations by compound, are derivations, and the raw annotation text stays in its record set.
We chose this design so that the chain from a published claim back to a source release is hashed end to end, and so that we never have to promise to maintain every old transform forever.

## Context and Problem Statement

A derivation is a record set computed from other record sets rather than from provider files, such as a filtered subset, a cluster table, a split assignment, a matched set, or a leakage report.
Version 0.1 ships a license filter, a date window, and parsers for the main sources of PubChem's drug-design annotations, and `ps.derive` writes each result as a new lock with its own snapshot ID.
Later releases add splits, cluster tables, and matched sets through the same call, so the record of how a record set was made has to cover them from the start.
The record's fields enter the snapshot ID, so their shape has to be fixed before the first release ([ADR 0002](0002-the-lockfile-is-the-product.md)).

Our first design described a record set's inputs in three ways that disagree.
In the first, `derived_from` held artifact hashes or another record set's root; in the second, it held the parent lock's ID; in the third, a derived lock held a pointer to its parent.
The `derived_from` entries were bare hex strings, which do not say which kind of object they name.
A second gap: `recompute` had no stated consequence, and nothing said what a newer provsnap does with a lock whose transform version it no longer ships.

Some derivations depend on outside programs.
A clustering by `MMseqs2` or a similarity table from `RDKit` is recorded by hash, and such a tool may not reproduce its output bit for bit across versions or machines.
The record of such a derivation must say, per transform, whether a rebuild is expected to reproduce the stored table exactly, and what a rebuild does when it does not.

PubChem annotations raise the question for parsed values.
A PubChem annotation is text that a source wrote, such as an HSDB solubility statement, and a study wants a number with a unit.
Our probes on 2026-11-29 found that the 1,000 annotations on page 1 of each of the `Solubility`, `LogP`, and `Dissociation Constants` headings all came from one source, the Hazardous Substances Data Bank (HSDB).
Pages are ordered by `ANID`, and HSDB holds the lowest values; later pages hold other sources, sometimes one per page, as on the last page of `LogP`, and sometimes several, as on the last page of `Solubility`.
Our census of 32 drug-design headings on the same day found value formats regular per source in the short-value headings, such as HSDB's `log Kow = 1.62` and Sanford-Burnham's `3.5 [ug/mL] (The mean of the results at pH 7.4)`, and free prose in the mechanism and pharmacology headings.
One source tends to write one heading's values in one style, so a parser fits one source and one heading.
A parser can misread text, and parsers improve, so the text the parser read has to stay in the lock's record sets, and the parser's version has to enter the snapshot ID.
A study also wants one row per compound, while one annotation can link several compounds and one compound can carry annotations from several sources ([ADR 0035](0035-pubchem-fetch-paths.md)).
The census also found that a plain heading cuts HSDB's items short, while its "(Complete)" variant holds them all, so a merge has to choose between two records of one source.

## Decision Drivers

- The chain from a published claim back to a source release is hashed end to end.
- Each reference says what kind of object it names.
- Every input that can change the output, including parameters, seed, and outside tool versions, enters the snapshot ID.
- A rebuild has one stated outcome for a transform that should reproduce exactly and one for a transform that may not.
- A newer provsnap can always verify a stored derived table, even when it no longer implements the transform.
- The shape of the record is fixed before 0.1, while the public transform interface can wait for more evidence.
- A value parsed from source text never replaces the text it was parsed from.

## Prior Art and Market

PROV, the provenance model of the W3C, defines the relation we need.
In PROV-O, the ontology form of PROV, "A derivation is a transformation of an entity into another, an update of an entity resulting in a new one".
In the same ontology, an activity `used` its inputs and an entity `wasGeneratedBy` an activity, and a `prov:Plan` "represents a set of actions or steps intended by one or more agents to achieve some goals" ([the PROV-O specification](https://www.w3.org/TR/prov-o/)).
PROV-DM, the PROV data model, distinguishes subtypes such as revision, quotation, and primary source ([the PROV-DM specification](https://www.w3.org/TR/prov-dm/)).
Croissant 1.1, the MLCommons metadata format for datasets, builds on PROV: it adopts `prov:wasDerivedFrom`, which indicates that an entity, such as a dataset or a part of one, "was derived from another entity".
Croissant also allows provenance to be attached to specific `RecordSet` and `Field` objects ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
PROV says what a derivation is and leaves open how to hash it, so on its own it does not make a chain verifiable.
Our typed references are a hashed form of `wasDerivedFrom`, and our `transform` is a hashed form of the plan.

Workflow systems record derivations to decide what to rerun.
`dvc.lock`, the lockfile of Data Version Control (DVC), records the state of a project's pipelines, with each dependency and output hashed by "`md5`, `etag`, or `checksum`", and "Full parameter dependencies (both key and value) are listed too" ([DVC documentation](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files)).
Snakemake reruns a job by default when any of `code`, `input`, `mtime`, `params`, or `software-env` changed, which "guarantees that results are consistent with the workflow code and configuration" ([Snakemake CLI](https://snakemake.readthedocs.io/en/stable/executing/cli.html)).
Its reports carry "provenance information" from stored metadata ([Snakemake reports](https://snakemake.readthedocs.io/en/stable/snakefiles/reporting.html)).
Nextflow computes each task's hash from metadata that includes the task inputs, the task script, and the container image or Conda environment.
Its documentation warns that "A process that merges inputs from different sources non-deterministically may invalidate the cache" ([Nextflow caching](https://docs.seqera.io/nextflow/cache-and-resume)).
Its data lineage, "an experimental feature added in Nextflow 25.04", gives each record a "lineage ID (LID)" ([Nextflow lineage](https://docs.seqera.io/nextflow/data-lineage)).
The RO-Crate Provenance Run Crate profile describes "step executions and intermediate outputs" and "MUST record the details of _tool_ executions orchestrated by the workflow" ([Provenance Run Crate](https://www.researchobject.org/workflow-run-crate/profiles/provenance_run_crate/)).

These systems describe a run of a workflow, and most of them use hashes to detect change rather than to identify a result for citation.
Provsnap's derivation record identifies a dataset: it is part of the snapshot ID that a paper cites.

| System | Records inputs by | Records parameters and tool versions | Hash identifies the result for citation | Policy for an old transform version |
| --- | --- | --- | --- | --- |
| W3C PROV, Croissant 1.1 | `wasDerivedFrom`, `used`, `wasGeneratedBy` | Through a plan or activity, as the author chooses | No | Not stated in the cited docs |
| `dvc.lock` | Hashes of dependencies and outputs | Parameter keys and values | No: detects change | Not stated in the cited docs |
| Snakemake | Stored metadata per output | Code, parameters, software environment | No: decides reruns | Not stated in the cited docs |
| Nextflow | Task hash; lineage IDs | Script, inputs, and container or environment | No: decides cache reuse; lineage is experimental | Not stated in the cited docs |
| RO-Crate Provenance Run Crate | Actions with objects and results | Tools as instruments | No: describes a run | Not stated in the cited docs |
| Provsnap derivation record | Typed references: `artifact`, `record_set`, `license_map` | Transform ID, version, parameters, seed, tools | Yes: part of the snapshot ID | Verify stored tables; refuse to re-derive with a typed error |

The derivation record serves those who publish derived datasets, such as train and test splits or leakage-filtered sets, and those who must check them.
Examples are a reviewer who wants to know which license assessment a filtered set used, or a company that must show that a test split was derived from a stated source release.

## Considered Options

1. A transform record and typed input references in `content`, parent snapshot IDs in `content.parents`, a declared `recompute`, and re-derivation only for shipped transform versions (chosen).
2. Bare hashes in `derived_from`, with the parent's ID in `context`.
3. Postponing the record to 0.4, with the public transform interface.

## Decision Outcome

We chose option 1.
First, it is the only option under which the whole chain is hashed: the parent IDs sit in `content.parents`, inside the snapshot ID, and each reference names its kind.
Second, declaring `recompute` gives `sync` one outcome for each kind of transform.
Third, limiting re-derivation to shipped versions keeps every lock verifiable while sparing us a promise to maintain every old transform.
Option 3 fails because the record's fields enter the snapshot ID and must be fixed before the first release.

### Rules

- Each record set names its transform in `content`: its ID, version, parameters, random seed, and any outside tool with that tool's version.
  All of them enter the snapshot ID.
- `derived_from` is a sorted list of typed references of the form `{"kind": …, "digest": "sha256:…"}`, where the kind is `artifact`, `record_set`, or `license_map`.
  A bare digest is invalid.
- A record set normalized from observed upstream responses has an empty `derived_from` and `"inputs": "observed"`.
- A derived lock lists the snapshot IDs of its parent locks in `content.parents`.
- Each transform declares `recompute` as `exact` or `pinned`.
    - `exact`: the same inputs give the same root on any machine, as for a filter, a date window, or a split seeded by hash.
      `sync` treats a different root re-derived from verified inputs as an integrity failure, and the report names the transform.
    - `pinned`: the output is recorded by hash, and an outside tool may not reproduce it bit for bit, as for a clustering by `MMseqs2` or a similarity table from `RDKit`.
      `sync` re-derives it, reports whether it reproduced, and keeps the stored table as the reference.
- `verify` checks a derived table against its root whatever its `recompute`.
- A provsnap release re-derives only the transform versions that it ships.
  For any other version it still verifies the stored tables, refuses to re-derive with a typed error, and names the provsnap release recorded in `context.tool`.
- `params` is a strict model for each transform.
  `tools` lists outside programs only, and is empty in 0.1.
- `ps.derive` is the only way to change a snapshot, and a lock is never edited in place.
- A value parsed from PubChem annotation text comes from a parser written for one source and one heading, which runs as a derivation.
  The parser's output is a record set of its own, and its `derived_from` names the annotation record set it read.
- The raw annotation text stays in the annotation record set exactly as served, and no parser or merge replaces it.
- The merge of PubChem annotations by compound, which gathers the annotations that the link record set ties to one compound, is a derivation too.
  Where a plain heading and its "(Complete)" variant were both read, the merge prefers the complete HSDB items.
- The merge that flags PubChem bioactivity rows which a recipe also reads from ChEMBL directly is a derivation as well ([ADR 0057](0057-pubchem-bioactivities.md)).
- Each parser and each merge carry their own ID, version, and strict `params`, and declare `recompute`, like any transform.
- The license filter and the date window are `exact`, and the transform interface stays private until 0.4.

### Consequences

- Good: the chain from a published claim back to a source release is hashed end to end, and each link says what kind of object it names.
- Good: a license filter names the license root that it used as a `license_map` input, so a derived lock pins the license assessment it was filtered by ([ADR 0017](0017-lock-in-three-parts.md)).
- Good: a stored derived table can always be verified against its root, by any later release.
- Bad: the promise that anyone who holds a lock can rebuild it gains a condition: the rebuild uses a provsnap release that implements the lock's transform versions.
  In exchange, we do not promise to maintain every old transform version forever.
- Good: a parser error is never baked into the data: the raw text stays in the record set, and a fixed parser gives a new derived lock beside the old one.
- Good: a reviewer can see which parser version turned a source's text into a value, because the parser's ID and version enter the snapshot ID.
- Bad: each transform carries its own version.
  Bumping one changes hashes, so the changelog marks it as a data-affecting change ([ADR 0053](0053-commit-messages-and-changelog.md)).
- Bad: a derived lock cannot be rebuilt without its parent locks, so a user who publishes a derived set must keep or publish the parents too.
- Bad: if a merged row carries the license key of each annotation it gathers, then a row that gathers sources under different licenses matches rules that name different licenses, gets `LicenseRef-provsnap-conflict` under [ADR 0030](0030-license-engine.md), and does not travel in a bundle ([ADR 0038](0038-bundle-verification.md)).
- Bad: parsers per source and heading are many small transforms, each with its own version and tests, and their number grows with the headings and sources that provsnap covers.
- Neutral: two filters and the first parsers are too little evidence to freeze the public transform interface, so transforms from outside provsnap wait for that interface in 0.4.
- Risk: a transform declared `exact` might turn out to depend on something outside its inputs, such as the iteration order of a set.
  `sync` would then report an integrity failure that names the transform, and the golden and property tests are where we expect to catch it first.

### Confirmation

- `tests/unit/core/test_derivation.py` checks the derivation record: typed references, the rejection of a bare digest, sorted `derived_from`, `inputs`, `recompute`, and the shapes of the license filter and the date window.
- `tests/unit/core/test_reader.py` checks that re-deriving needs every transform and version, and that a derived lock needs no source.
- The known-answer vectors include `lock-derived-window`, `lock-derived-license-filter`, and the unknown-transform cases, which the blind verifier in `tests/oracle/` checks ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Tests for each PubChem parser, with recorded annotation text as fixtures, arrive with the parser; a test that the annotation record set keeps its raw text after a parser runs arrives with the first one.
- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` still select PubChem annotations per compound; both will be revised to match the selection by heading that the parsers read ([ADR 0035](0035-pubchem-fetch-paths.md)).
- A test that locks a fixture, bumps the version of the fixture's transform, and expects `sync` to verify the stored table and refuse to re-derive with the typed error lands with `ps.derive` and `sync` ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).

## Pros and Cons of the Options

### A Hashed Transform Record with Typed References

The transform and its inputs are in `content`, references are typed, parents are in `content.parents`, `recompute` is declared, and only shipped versions are re-derived.

- Good, because the whole chain is hashed and each reference names its kind.
- Good, because parameters, seed, and tool versions change the snapshot ID, so two derivations that differ in any of them get different snapshot IDs.
- Good, because rebuild outcomes are stated for exact and pinned transforms.
- Good, because old locks stay verifiable without old transform code.
- Bad, because a rebuild may need an older provsnap release.
- Bad, because every transform version bump is a data-affecting change.

### Bare Hashes in `derived_from`, with the Parent's Identifier in `context` Only

Keep untyped hex strings and record the parent lock only in the unhashed `context`.

- Good, because it is the smallest change to our first design.
- Bad, because the chain from a published claim back to a source release would not be hashed, since `context` is outside the snapshot ID.
- Bad, because a bare hash does not say whether it names an artifact, a record set, or a license map.

### Postponing the Record to 0.4

Define the derivation record together with the public transform interface.

- Good, because the record could be designed with more transforms in hand.
- Bad, because the record's fields enter the snapshot ID, so its shape has to be fixed before the first release.
- Bad, because the two 0.1 transforms would ship with a record that 0.4 would have to replace, changing their IDs.

## Open Questions and Further Research

- Which outside tools that later transforms will use, such as `MMseqs2` for clustering and `RDKit` for similarity, reproduce their output bit for bit given the same version, and under which settings (threads, platform, random seed)?
  The answer decides which future transforms can be `exact`, and needs a benchmark across machines and versions (research priority: high).
- How should a `pinned` transform's report express "did not reproduce": as a count of differing records, a similarity measure, or a pass or fail against a tolerance?
  We would study what reviewers need when a cluster table differs, before the first `pinned` transform ships (research priority: medium).
- Can the derivation record be exported to PROV-O and to the `prov:wasDerivedFrom` term of Croissant 1.1 without loss, so that tools that read those standards can follow the chain?
  We would write the mapping and validate it against Croissant's tooling (research priority: medium).
- Which PubChem parsers ship in 0.1, and can every parser declare `exact`?
  The parsers depend on the drug-design headings and their main sources, which our census measured and the final heading list will fix ([ADR 0035](0035-pubchem-fetch-paths.md)).
  A parser that uses no outside tool should reproduce its output given the same input, and property tests over recorded text would show whether each one does (research priority: high).
- How does a parser's output, or a merged row, inherit a license from the annotations it read?
  A parsed value comes from one annotation of one source, while a merged row can gather several sources, which could make its license a conflict when their licenses differ.
  A rule that labels derived rows, written with the license registry's format, would settle it (research priority: medium).
- How long should a provsnap release that implements a given transform version stay installable, and should old transform versions be published as a separate package?
  The answer bounds the condition on "anyone can rebuild", and depends on how often transforms change in practice (research priority: low).

## Related Decisions

- [ADR 0002](0002-the-lockfile-is-the-product.md): why the record's shape must be fixed before the first release.
- [ADR 0017](0017-lock-in-three-parts.md): `content`, `licensing`, and `context`, and why the license root is a typed input.
- [ADR 0026](0026-as-of-tiers.md): the tiers of the input record sets and the outcomes of `sync`.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): an unknown transform is refused by name, without guessing.
- [ADR 0029](0029-determinism-scope.md): the versions of the transforms that ran are one of the three inputs of `content`.
- [ADR 0030](0030-license-engine.md): the license assessment that a license filter pins, and the conflict license of a merged row.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem annotation records that the parsers and the merge read.
- [ADR 0038](0038-bundle-verification.md): bundles, which leave conflicting rows out.
- [ADR 0053](0053-commit-messages-and-changelog.md): a transform version bump is marked as data-affecting in the changelog.
- [ADR 0057](0057-pubchem-bioactivities.md): the bioactivity merge that flags rows shared with ChEMBL.

## References

1. [PROV-O: The PROV Ontology](https://www.w3.org/TR/prov-o/).
   W3C Recommendation, 30 April 2013.
   Accessed 2026-11-28.
2. [PROV-DM: The PROV Data Model](https://www.w3.org/TR/prov-dm/).
   W3C Recommendation, 30 April 2013.
   Accessed 2026-11-28.
3. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
   MLCommons, 2026-01-29.
   Accessed 2026-11-28.
4. [dvc.yaml Files](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files).
   DVC documentation.
   Accessed 2026-11-28.
5. [Command line interface](https://snakemake.readthedocs.io/en/stable/executing/cli.html).
   Snakemake 9.27.2 documentation.
   Accessed 2026-11-28.
6. [Reports](https://snakemake.readthedocs.io/en/stable/snakefiles/reporting.html).
   Snakemake 9.27.2 documentation.
   Accessed 2026-11-28.
7. [Caching and resuming](https://docs.seqera.io/nextflow/cache-and-resume).
   Seqera, Nextflow documentation.
   Accessed 2026-11-28.
8. [Getting started with data lineage](https://docs.seqera.io/nextflow/data-lineage).
   Seqera, Nextflow documentation.
   Accessed 2026-11-28.
9. [Provenance Run Crate](https://www.researchobject.org/workflow-run-crate/profiles/provenance_run_crate/).
   Workflow Run RO-Crate working group, profile version 0.6.
   Accessed 2026-11-28.
