# ADR 0024: The Selection Recorded in the Lock

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

The `content` part of every lock holds each source's normalized selection: the requested IDs, the record sets, the file kinds, and the text of each ChEMBL query with its declared columns.
For PubChem annotations, the main selection is by heading, so the lock records the headings and any restriction to named sources or license labels, with the registry version a label was resolved against.
Only named compounds form a list of requested compound IDs.
Beside the selection, `content` holds a `missing` list with a reason code for every ID that the selection requested or discovered and did not select, so every requested ID is either a selected record or listed as missing.
An empty ID list is also rejected.
We chose these rules because the lockfile is the product, so a lock alone must be enough to plan a rebuild, and because the upstream services we probed drop missing IDs without saying so.

## Context and Problem Statement

`sync` rebuilds a dataset from its lock, and anyone who holds the lock is meant to be able to run that rebuild.
A lockfile that is the product ([ADR 0002](0002-the-lockfile-is-the-product.md)) has to be enough on its own.
Provsnap hosts nothing ([ADR 0003](0003-provsnap-hosts-nothing.md)): a lock travels as a normalized recipe plus hashes, and no server of ours keeps a copy of what a user selected.
Our first lock design fell short of that standard.
It recorded only each source's ID, pin, tier, and date window, and it left out the ID list, the files requested, the record sets, and the ChEMBL query, and a lock without its selection cannot plan a fetch.

The way a recipe states its selection raises the next problem.
A recipe can name its IDs in a side file, and a user can write the same selection in many ways: in another order, with other letter case, or with duplicates.
A lock that copied the recipe's text would give two snapshot IDs to two users who asked for the same records.
A lock that pointed at the side file would need that file to travel with it, and a lock whose side file was lost could no longer be rebuilt.

Upstream services add a third problem, because the two we probed drop missing IDs without saying so.
Our probes of the Protein Data Bank of the Research Collaboratory for Structural Bioinformatics (RCSB PDB) sent a GraphQL batch of six IDs that included the removed entry `1HHB`, and the answer held five entries and no `errors` member.
The PubChem PUG-REST service answered a batch that held a nonexistent compound ID with HTTP 200 and a bare `{"CID": 2147483000}`.
A lock with no account of such IDs gives the same records for two different upstream states, and its reader cannot tell that something it asked for never arrived.

Removal is not rare at the PDB: in our probes the archive held 4,768 obsolete entries, 87 of them removed in 2026 ([ADR 0026](0026-as-of-tiers.md)).
The Worldwide Protein Data Bank (wwPDB) calls removed entries obsolete, and states that "Obsolete entries remain available to the public through the ftp archive" ([wwPDB policy](https://www.wwpdb.org/documentation/policy)).
The RCSB Data API serves current entries, and in our probes a removed entry returned `null` from GraphQL and 404 from the REST endpoint.
A selection made at one date can name entries that a later rebuild cannot fetch from the API, and the lock has to say which ones and why ([ADR 0026](0026-as-of-tiers.md)).

PubChem adds a fourth problem, because its main selection names no records at all.
Our first lock design recorded a PubChem annotation selection as requested compound IDs together with headings.
We have since made the selection by heading the main use: a recipe names annotation headings, optionally restricted to named sources or license labels, and provsnap reads every annotation under each ([ADR 0035](0035-pubchem-fetch-paths.md)).
A recipe may still name a few compounds, which is not the dominant use.
A selection by heading resembles a selection by date window: the lock records how the records were chosen, and the records themselves are discovered.
A restriction to license labels adds a dependency of its own, because a label is assigned by the license registry ([ADR 0030](0030-license-engine.md)), and a newer registry can map a label to other sources.
PubChem's bioactivities add assay versions, which upstream serves again, so a pin can name them ([ADR 0057](0057-pubchem-bioactivities.md)).

Date windows raise smaller questions of their own.
A date window can exclude an ID that the recipe named, and the lock has to either list that ID or count it.
A source with no ID list discovers its records by a window, and the lock has to decide whether to list the discovered IDs again.
Empty input raises the last question: an ID file can be empty, for example after a failed export, and the lock has to decide whether that means "no records" or "no list".

## Decision Drivers

- A lock alone is enough to plan a fetch, with no recipe and no side file.
- The snapshot ID depends on what was selected, not on how the recipe wrote it.
- An ID that upstream drops without a word still leaves a trace in the hashed part of the lock.
- A reader can check the accounting from a bare lock.
- The lock stays a size that can be committed, cited, and shared.
- A mistake in the input, such as an empty export file, fails loudly instead of selecting something unintended.

## Prior Art and Market

Package managers solved the first half of this problem for software.
npm's `package-lock.json` "describes the exact tree that was generated, such that subsequent installs are able to generate identical trees, regardless of intermediate dependency updates".
Each entry records where the package "was actually resolved from" and an integrity string for the artifact ([npm docs](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json)).
The lockfile of `uv` "contains the exact resolved versions that are installed in the project environment" and "should be checked into version control" ([the `uv` documentation](https://docs.astral.sh/uv/concepts/projects/layout/)).
Both lockfiles record the resolved selection, not the request, and both are enough to install without running the resolver again.
Neither needs a list of things that were asked for and not found, because a package that cannot be resolved stops the install.
Removed entries are a normal part of an archive's history, so a data lock cannot stop on every missing record and has to record them instead.

The closest prior art for data is the query store of the Working Group on Data Citation of the Research Data Alliance (RDA).
Pröll and Rauber write that "The query store records for each query the timestamp of execution, the query string" and "a hash key of the result set for the verification".
They add that "a persistent identifier is assigned to the query", so a subset can be retrieved "again at any point in time" by executing the query once more on versioned data ([Pröll and Rauber 2017](https://dlib.org/dlib/january17/proell/01proell.html)).
Our window-only selection and PubChem's selection by heading follow the same idea: the window or the headings, with the pin, correspond to the timestamped query, and the record-set root corresponds to the result-set hash.
The RDA design assumes that the data provider keeps versioned data and runs the query store.
That assumption does not hold for provsnap, a client of providers that mostly do not keep their past ([ADR 0026](0026-as-of-tiers.md)), so where the user gave an explicit ID list we record the list itself.

Some data publishers freeze query results on their side.
The Global Biodiversity Information Facility (GBIF) is one: under its data user agreement, "users who download data agree to cite a DOI" ([GBIF's citation documentation](https://techdocs.gbif.org/en/data-use/citation)), a digital object identifier.
GBIF provides these identifiers "for downloads of records from one or more datasets" ([GBIF data blog](https://data-blog.gbif.org/post/search-download-analyze-cite)).
The scheme works because GBIF keeps the download.
Hugging Face datasets are frozen on the host's side as well, by pinning a whole repository: "Use the `revision` parameter to specify the dataset version you want to load".
There, a revision is a "tag name, or branch name, or commit hash" ([Hugging Face docs](https://huggingface.co/docs/datasets/loading)).
A revision pins files that someone has already assembled, not a selection from a public database.

A third group, the provenance standards, describes in general terms how an activity uses and generates entities.
PROV, the provenance model of the W3C, relates activities to entities.
"Usage is the beginning of utilizing an entity by an activity", and "Generation is the completion of production of a new entity by an activity" ([the PROV-O specification](https://www.w3.org/TR/prov-o/)).
The same specification says that a `prov:Plan` "represents a set of actions or steps intended by one or more agents to achieve some goals".
Croissant 1.1 "recommends using the W3C PROV Ontology (PROV-O) to describe provenance" ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
PROV-O can list the members of a selection, since "A collection is an entity that provides a structure to some constituents, which are themselves entities" ([the PROV-O specification](https://www.w3.org/TR/prov-o/)).
We found no term in either standard for a member that was requested and failed to arrive, and those members decide whether two locks describe the same data.

| Approach | What it records about the selection | Enough on its own to rebuild | Accounts for requested items not found |
| --- | --- | --- | --- |
| npm `package-lock.json` | The exact resolved tree, with source and integrity | Yes, for installation | Not needed: resolution failure stops the install |
| `uv.lock` | The exact resolved versions, across platforms | Yes, for installation | Not needed, for the same reason |
| RDA query store | The query, its timestamp, a result-set hash, a query persistent identifier (PID) | Only with the provider's versioned data | Not specified |
| GBIF download DOI | A download made with stated filters | Yes, while GBIF keeps the download | Not applicable |
| Hugging Face `revision` | A commit of a dataset repository | Yes, while the Hub keeps the commit | Not applicable |
| Provsnap lock | Normalized IDs, record sets, file kinds, query text, PubChem headings and restrictions, assay versions, window, pin | Yes, with no recipe or side file | Yes: every requested ID is selected or in `missing` |

The people who need the last column of that table are those who must show which records went into a test set and which did not.
They are model developers who publish benchmarks, reviewers who check them, and companies that audit a vendor's evaluation.
For them a silently shorter dataset changes a benchmark without changing anything a reader can see.

## Considered Options

1. The normalized selection in `content`, with a `missing` list that accounts for every requested ID, and an empty ID list rejected (chosen).
2. A digest of the ID list in `content`, with the list shipped beside the lock.
3. The selection left in the recipe.
4. The IDs that a window excludes counted instead of listed in `missing`.
5. An empty ID list accepted as a valid selection of nothing.
6. For PubChem annotations, the requested compound IDs with their headings, as our first design recorded them.
7. A restriction to license labels recorded as the sources each label resolved to.

Options 4 to 7 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
Options 2 and 3 leave a lock unable to plan a fetch on its own, and planning a fetch from the lock alone is the first driver and the reason the lockfile can be the product.
Normalizing the list before it enters `content` meets the second driver.
The `missing` list meets the third and fourth drivers: an ID that upstream drops is a hashed entry with a reason, and the rule that every requested ID is selected or missing can be checked from the lock.
That list costs lock size, which we accept and estimate below.
Rejecting an empty list meets the last driver.
Option 6 fails because the main PubChem selection names headings, not compounds, so a list of compound IDs would record a request the recipe never made.
For option 7 we chose instead to record the label with its registry version, which keeps what the user asked for in the lock and still lets the fetch be planned again.

### Rules

- `content` holds each source's normalized selection: the requested IDs, the record sets, the file kinds, and the text of each ChEMBL query with its declared columns ([ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md)).
  The lock alone is enough to plan a fetch, without the recipe or any file that it names.
- An ID list is normalized before it enters `content`.
  Each ID takes its source's canonical form, and the list is deduplicated and sorted.
- `content` also holds a `missing` list of the IDs that the selection requested or discovered and did not select, each with a reason code.
  Every requested ID is either the ID of a selected record or listed in `missing`.
- An entry that was public at the pinned state and has been removed since is listed with the reason `removed`, whether it was requested or discovered.
- A requested ID that the selection's date window excludes is listed with the reason `outside_window`.
- A selection with no ID list, which discovers its records by a date window, records the window and the pin.
  The discovered IDs are not listed again, because they are the `_id` values of the source's `entries` record set.
- A PubChem selection by heading, the main use, records each selected heading with its heading type, and any restriction to named sources (`SourceName`) or to license labels.
  It lists no requested compound IDs.
- A restriction to license labels records each label together with the version of the license registry it was resolved against.
  Planning the same fetch again needs that registry version, so for such a selection the registry version is part of what the selection depends on.
- The annotations that a selection by heading discovers are not listed again, because the annotation record set holds them.
- A selection by heading fetches the compounds its annotations link unless the recipe turns that off ([ADR 0035](0035-pubchem-fetch-paths.md)), and the selection records that choice.
- A PubChem bioactivity selection on the per-assay path records each assay it reads with its version and revision ([ADR 0057](0057-pubchem-bioactivities.md)).
- A PubChem selection may also name compounds, which is not the dominant use.
  Their IDs form a requested ID list, normalized and accounted for like any other.
- An ID list holds at least one ID.
  An empty list in a recipe, and an ID file that holds no ID, are rejected as an invalid selection (`recipe.invalid_selection`).
  An empty list is never read as no list.

### Consequences

- Good: the order, letter case, and duplicates of an ID list in the recipe or in its ID file do not change the snapshot ID.
- Good: a lock can be rebuilt after the recipe and its side files are gone.
- Good: an ID that upstream drops without a word still leaves a trace in `content`, with its reason, so two upstream states that differ only by a missing record give two different locks.
- Good: every adapter reconciles each requested ID against what upstream returned, so silent omission will be a tested behavior of each adapter rather than an accident of each API.
- Good: a PubChem selection by heading is a short list of headings and restrictions, so it adds little to the lock and discloses no list of compounds.
- Bad: a selection restricted by license label cannot be planned again without the registry version it names, and a new registry version gives it a new snapshot ID ([ADR 0017](0017-lock-in-three-parts.md)).
- Good: an empty ID file, such as the output of a failed export, stops the run with an error.
  Reading that file as no list would instead select every record in the window of a source that discovers its records by window.
- Bad: an ID list makes the lock larger.
  By our estimate, 100,000 named PubChem compound IDs add about 0.9 megabytes.
- Bad: when a narrow window excludes most of a long ID list, `missing` holds most of the list as well, so the lock carries the excluded IDs twice, once in the list and once in `missing`.
- Bad: a lock shows every ID its author asked for, including the ones that were not selected.
  A lock shared outside a company discloses the company's ID list, which some users will treat as confidential (see Open Questions).
  A PubChem selection by heading names public headings and sources instead, so this cost falls on named compounds and on the other sources' ID lists.
- Neutral: the reason codes form a closed vocabulary, which grows by decision record within lock version 1 ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
  The draft of the lock specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)) proposes two more reasons beside `removed` and `outside_window`, which await approval: `not_found`, for an ID that upstream has no public record of, and `after_pin`, for a record that entered the source after the pinned state.
- Risk: an adapter that misreads an upstream answer could list a present record as missing, or the reverse.
  The accounting rule catches an ID that is neither selected nor missing; an ID with the wrong reason passes that rule, and the adapter contract suite is where we would notice it.

### Confirmation

- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` still record a PubChem annotation selection as compound IDs together with `headings`.
  Both will be revised to match this record, with the selection by heading as the main form.
- `tests/unit/core/test_selection.py` checks the accounting: every requested ID is selected or missing, and a returned ID outside the window is missing with `outside_window`.
  It also checks that the IDs sort in byte order and that, for a selection with no ID list, a discovered ID appears only when it is missing.
- `tests/unit/core/test_recipe.py` checks that an empty ID list is rejected with `recipe.invalid_selection`, and `tests/unit/core/test_ids.py` checks the same for an ID file that holds no ID.
- The known-answer vectors of the lock specification include `select-accounting-*` cases, which the vector tests and the blind verifier in `tests/oracle/` both check ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Two checks wait for code that does not exist yet.
  A test that deletes the recipe and its side files and runs `sync` from the lock alone against a fixture transport lands with `sync`.
  A case in the adapter contract suite, which feeds an adapter a batch with one missing ID and expects that ID in `missing`, lands with each adapter ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md), [ADR 0052](0052-milestones-with-local-exit-criteria.md)).

## Pros and Cons of the Options

### The Normalized Selection and a Complete `missing` List Inside `content`

The lock holds the sorted, deduplicated, canonical IDs, the record sets, the file kinds, the query text, and a `missing` list with a reason for every requested ID that was not selected.

- Good, because the lock alone can plan a fetch.
- Good, because the way a user wrote the list does not change the snapshot ID.
- Good, because silent omissions by upstream become visible and hashed.
- Good, because the rule "selected or missing" can be checked from a bare lock.
- Bad, because the lock grows with the ID list, and with `missing` when a window excludes many IDs.
- Bad, because the requested IDs are visible to anyone who receives the lock.

### A Digest of the Identifier List in `content`, with the List Beside the Lock

`content` holds only a digest of the ID list, and the list travels as a separate file.

- Good, because the lock stays small whatever the size of the list.
- Good, because the list itself need not be shown to someone who receives only the lock.
- Bad, because the lock is no longer enough alone: without the side file nobody can plan a fetch.
- Bad, because a second file must be kept, cited, and deposited together with the lock.

### The Selection Left in the Recipe

The lock refers to the recipe, and the recipe holds the selection and names its side files.

- Good, because nothing is copied.
- Bad, because the recipe and every file it names must travel with the lock.
- Bad, because the recipe's spelling of the list, with its order, case, and duplicates, would decide what the lock means.

### Excluded Identifiers Counted Instead of Listed

IDs that the window excludes leave `missing` and appear only as a count.

- Good, because a lock stays small when a window excludes most of a long ID list.
- Bad, because the lock would no longer show which requested IDs were left out, only how many.
- Bad, because the accounting rule "every requested ID is a record or in `missing`" would have an exception that a reader must remember.

### An Empty Identifier List as a Valid Selection of Nothing

An empty list in a recipe gives a lock with no records.

- Good, because the rule is simple and has no special case.
- Bad, because the usual cause of an empty list is a mistake, such as a failed export, and the mistake would produce a valid lock.
- Bad, because a reader could confuse an empty list with no list, and for a window-only source no list means every record in the window.

### Requested Compound Identifiers with Headings, for PubChem Annotations

The lock records a PubChem annotation selection as the compound IDs requested, each with the headings to read for it.

- Good, because the accounting would cover every annotation request by compound.
- Bad, because the main selection asks for headings across PubChem, so the lock would record a list the recipe never gave.
- Bad, because such a list would grow with the compounds that the headings happen to link, and would disclose them.

### License Labels Recorded as the Sources They Resolved To

The lock would replace each label with the list of sources the registry mapped it to.

- Good, because the lock could be planned again without any registry.
- Bad, because the lock would no longer say what the user asked for, a license, only which sources happened to carry it.
- Bad, because a reader could not tell a list of sources the user named from one a label produced.

## Open Questions and Further Research

- How large do locks become for realistic selections, such as 1,000,000 named PubChem compounds or a ChEMBL query with long declared columns, and at what size do users stop committing them to version control?
  We would measure lock size and read time over a set of realistic recipes, and decide whether a later lock version needs a compact form for long lists (research priority: medium).
- Does the disclosure of requested IDs block adoption by companies, which may consider their compound or target lists confidential?
  For PubChem the main selection by heading discloses no compound list, which narrows the question to named compounds, RCSB PDB entry lists, and ChEMBL queries.
  A user study with pharmaceutical and AI drug-discovery teams would tell us whether they need a redacted lock, for example one that carries only a digest of the list beside a full private copy.
  The same study would show what such a lock could still prove (research priority: high).
- How does the lock account for a linked compound that PubChem does not return?
  The rule that every ID the selection discovered and did not select is in `missing` applies, but such a compound is not `removed` in any sense a `forward` record set can show, and the reason `not_found` still awaits approval.
  The adapter contract suite, with a recorded bare object for a linked ID, would show which reason fits (research priority: medium).
- How is the registry version of a label restriction written: as a provsnap release, or as a digest of the registry file?
  A digest names the exact rules, while a release is easier to install again; and a `sync` under another registry version needs a stated outcome ([ADR 0026](0026-as-of-tiers.md)) (research priority: medium).
- How do other biomedical APIs report requested IDs they cannot return, and can each adapter tell `removed` from `not_found` reliably?
  For the RCSB PDB the holdings files distinguish removed entries.
  For PubChem, the National Center for Biotechnology Information (NCBI) publishes a `killed-CIDs` list, which we plan to read as a drift hint in 0.2.
  We do not yet know whether that list is complete and timely enough for the adapter to tell `removed` from `not_found`.
  A survey of the APIs that later adapters will use, such as UniProt and the NCBI E-utilities, would show which reason codes each can support (research priority: medium).
- When a window excludes most of a long ID list, should a later lock version allow a compact `missing`, such as a digest plus a count, while the accounting can still be checked?
  A design note that weighs the ease of checking against size would settle it (research priority: low).
- Can the selection in `content` be exported to PROV-O or Croissant without loss, so that tools that read those formats can see what was requested and what was missing?
  We would write the mapping and test it against the Croissant 1.1 validator (research priority: low).

## Related Decisions

- [ADR 0002](0002-the-lockfile-is-the-product.md): the lockfile is the product, which is why the lock must be sufficient alone.
- [ADR 0003](0003-provsnap-hosts-nothing.md): provsnap hosts nothing, so no server can hold the selection for the lock.
- [ADR 0017](0017-lock-in-three-parts.md): `content` is the hashed part of the lock that holds the selection.
- [ADR 0025](0025-date-window-semantics.md): the window rules that decide which requested IDs are `outside_window`.
- [ADR 0026](0026-as-of-tiers.md): the tiers and the `removed` entries that a rebuild reports.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): how the closed vocabulary of reason codes grows.
- [ADR 0030](0030-license-engine.md): the registry of license labels that a PubChem selection may restrict to.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem selection by heading and the named-compound option.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL query text and declared columns recorded in the selection.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem bioactivity selections and their assay versions.

## References

1. [package-lock.json](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json).
   npm documentation, CLI version 10.9.11.
   Accessed 2026-11-28.
2. [Structure and files (the lockfile)](https://docs.astral.sh/uv/concepts/projects/layout/).
   Astral, uv documentation.
   Accessed 2026-11-28.
3. [Enabling Reproducibility for Small and Large Scale Research Data Sets](https://dlib.org/dlib/january17/proell/01proell.html).
   Stefan Pröll and Andreas Rauber, D-Lib Magazine 23(1/2), January/February 2017, doi:10.1045/january2017-proell.
   Accessed 2026-11-28.
4. [GBIF Technical Documentation on Data Citation](https://techdocs.gbif.org/en/data-use/citation).
   GBIF Technical Documentation.
   Accessed 2026-11-28.
5. [Search, download, analyze and cite (repeat if necessary)](https://data-blog.gbif.org/post/search-download-analyze-cite).
   Daniel Noesgaard, GBIF Data Blog, 2019-10-04.
   Accessed 2026-11-28.
6. [Load](https://huggingface.co/docs/datasets/loading).
   Hugging Face, Datasets documentation v5.2.0.
   Accessed 2026-11-28.
7. [PROV-O: The PROV Ontology](https://www.w3.org/TR/prov-o/).
   W3C Recommendation, 30 April 2013.
   Accessed 2026-11-28.
8. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
   MLCommons, 2026-01-29.
   Accessed 2026-11-28.
9. [wwPDB Deposition Policies and wwPDB Biocuration Procedures](https://www.wwpdb.org/documentation/policy).
   Worldwide Protein Data Bank, Section A, version 5.6, October 2026.
   Accessed 2026-11-28.
