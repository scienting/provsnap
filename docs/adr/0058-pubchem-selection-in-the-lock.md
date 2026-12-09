# ADR 0058: A PubChem Selection in Two Parts, with Filters Per Heading, a Pinned Label Registry, and Assays by ID

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

One PubChem source in a recipe may combine whole headings with named compounds, recorded in the lock's `content` as two parts whose records form one union.
A heading entry may carry a source filter ([ADR 0059](0059-one-source-filter-for-every-source.md)) or a restriction to license labels; a label restriction records its registry in `content` by version and SHA-256 digest, so only then does the snapshot ID depend on it.
Both PubChem bioactivity paths are selected by an explicit list of assay IDs (AIDs) with an optional source filter; the per-assay path records each AID's resolved version and revision, and selection by target waits.
In that order, the reasons are: an annotation record is the same from either path; each heading has its own sources and licenses; and a registry named by version and digest can be found and checked.

## Context and Problem Statement

Three earlier records decided what a PubChem selection holds.
[ADR 0035](0035-pubchem-fetch-paths.md) made the selection by heading the main use: a recipe names annotation headings, each the leaf `TOCHeading` of heading type Compound, optionally restricted to named sources, by the `SourceName` that PubChem gives each annotation's source, or to license labels.
A license label is a license ID that a curated rule of the license registry assigns to an annotation source, and the registry ships with provsnap as data ([ADR 0030](0030-license-engine.md)).
The same record kept named compounds as a smaller option, whose annotations come from whichever path costs fewer requests.
It made an annotation record identical whichever path produced it, with the compound links in a record set of their own.
[ADR 0024](0024-selection-recorded-in-the-lock.md) recorded the selection in `content`, the part of the lock that the snapshot ID hashes ([ADR 0017](0017-lock-in-three-parts.md)): the headings and their restrictions, each label with the registry version it was resolved against, and named compounds as a requested ID list.
[ADR 0057](0057-pubchem-bioactivities.md) read PubChem's bioactivities per assay at a pinned version and revision, kept the rows that ChEMBL deposited by default, with a filter by depositor, and added a bulk path.

Those records left the shape of the selection open.
ADR 0024 asked whether the registry version of a label restriction is written as a release or as a digest of the registry file.
ADR 0035 asked how a recipe writes named compounds beside headings.
ADR 0057 asked how a selection by target resolves the gene ID, the gene symbol, and the protein accession, which give different assay lists.
The draft of the lock specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)) and the recipe model in `src/provsnap/_core/recipe.py` still record a PubChem selection as compound IDs together with `headings`, and neither has a bioactivity selection.
The next draft has to replace that shape, and five questions about it need answers first.

The first is whether one source may hold both kinds of selection.
A study may want every annotation under a few headings across PubChem, together with every annotation of a handful of compounds.
The draft specification and the recipe model accept each source once per recipe, and reject a second with `recipe.duplicate_source`, so a rule of one mode per source would split such a study across two recipes and two locks.
The two kinds read PubChem differently: a heading selection reads every page of each heading, and a named-compound selection takes the cheaper of each compound's own record and the filtered heading pages ([ADR 0035](0035-pubchem-fetch-paths.md)).
That rule cannot hold for the "(Complete)" variants: the PUG-View records of compounds 2244, 702, 1983, and 2519 that we read on 2026-11-29 held 348 to 414 headings each and no "(Complete)" heading, only a closing item pointing to the variant.
So a compound's own record would select fewer variant annotations than the variant heading's pages, and an exception to the cheaper path of ADR 0035 is needed for the selection to be the same on every path.
They can still meet in one record set, because ADR 0035 requires one annotation to give the same record from either path, and a cross-path contract test planned with the PubChem adapter will check it on recorded responses.

The second is where a restriction attaches.
Our census of drug-design headings on 2026-11-29, described in [ADR 0035](0035-pubchem-fetch-paths.md), read every page of 32 headings and of the 13 "(Complete)" variants among them, and found that sources and their license statements differ sharply from one heading to the next.
The Hazardous Substances Data Bank (HSDB) appears under 30 of those 45 headings, and DrugBank under 12.
The license statement that PubChem shows for DrugBank names the Creative Commons Attribution-NonCommercial 4.0 International license, and DrugBank is the only source of `Caco2 Permeability`, `Pharmacodynamics`, and `Protein Binding`.
The Sanford-Burnham Center for Chemical Genomics supplies 57,859 of the 73,861 annotations of `Solubility` and states no license.
Across the 32 plain headings, by our reading of each source's statement, 30.1% of annotations allow reuse for any purpose, 3.1% are share-alike, 33.1% are noncommercial or under custom terms, and 33.7% are of unknown terms, almost all because their source states no license.
Each source's `LicenseNote` and `LicenseURL` were the same in all its annotations under every heading, so a label set per source describes that source the same way wherever it appears.
A restriction filters the annotations read and does not change the pages read ([ADR 0035](0035-pubchem-fetch-paths.md)), so the place it is set costs no requests.

The third is how `content` names the registry behind a label.
[ADR 0017](0017-lock-in-three-parts.md) and [ADR 0024](0024-selection-recorded-in-the-lock.md) already put the registry in `content` for a selection restricted by label, because planning the same fetch again needs the registry that resolved the labels.
For every other selection the registry stays out of `content`, so a correction to it changes only `licensing_id` ([ADR 0029](0029-determinism-scope.md)).
ADR 0024 left open how the registry is written there.
The `licensing` part of a lock, as the draft specification and `src/provsnap/_core/licensing.py` write it, names the registry that assessed the licenses by `version`, the registry's own version string, and `sha256`, the digest of the registry file's bytes as the engine loaded them.

The fourth is how bioactivities are selected.
PubChem can resolve several keys to a list of assays: a target, a depositor, an activity name, or an explicit list of AIDs ([ADR 0057](0057-pubchem-bioactivities.md)).
For one target, EGFR, [ADR 0057](0057-pubchem-bioactivities.md) found 4,589 assays by gene ID, 4,627 by gene symbol, and 6,572 by protein accession, each list holding assays the others miss.
It also found that reading one depositor's assays through the API, for ChEMBL's 1,953,598 assays, would take about 5.7 days at the rate we allow.
An explicit list names its assays, and each resolves to the version and revision current when the lock is made.

The fifth is how a recipe spells all this.
A recipe is TOML, read strictly, so an unknown key is an error ([ADR 0014](0014-toml-recipes.md)).
We weighed a table of its own for each part of a PubChem selection, which mirrors the lock's parts, against flat keys in `[source.select]`.
We also weighed where the window goes: in `[source.select]`, where an `rcsb` selection has it, or inside the table of named compounds, the only part of a PubChem selection that a window tests.
[ADR 0025](0025-date-window-semantics.md) left open how a window applies to a PubChem selection by heading, which names no records.

So the question is what shape the next draft of the lock specification gives a PubChem selection: its two kinds, its restrictions, the registry behind its labels, its bioactivities, and its spelling in a recipe.

## Decision Drivers

- A lock alone is enough to plan the same fetch again, a selection restricted by label included.
- The snapshot ID depends on the registry only where the registry chose the records, and a reader can find that registry and check that a copy is the same file.
- One recipe can state everything a study needs from one source, without splitting it across recipes or locks.
- The choice of fetch path never changes a record or its hash.
- A restriction admits exactly what its author meant, at the grain where sources and licenses differ.
- A recipe's shape mirrors the lock's parts and matches the other sources where it can.
- The selection depends on no question that research has not yet settled.
- PubChem's bioactivities, a main reason provsnap exists, reach the specification and its vectors without waiting for a further draft.

## Prior Art and Market

Tools that write a reproducible artifact record a filtered or parameterized selection in one of two ways: they record the request beside what it resolved to, or they record only the result.

Several record both.
Data Version Control (DVC) maintains a `dvc.lock` file "To record the state of your pipeline(s) and help track its outputs" ([DVC, `dvc.yaml` files](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files)).
In it, "Full parameter dependencies (both key and value) are listed too", and each dependency and output carries "a content hash field".
A parameter that filters a dataset is therefore recorded by value beside the hashes of what it produced.
When DVC imports data from another repository, the documentation's example records both `rev: cats-dogs-v1`, the revision as requested, and `rev_lock`, a 40-character hexadecimal revision ([DVC, `import`](https://doc.dvc.org/command-reference/import)).
The page says that "The `url` and `rev_lock` subfields under `repo` are used to save the origin and version of the dependency, respectively".
Nix writes `flake.lock` "To ensure reproducibility", and each input in it has an `original`, "The original input specification from `flake.nix`", and a `locked`, "The locked input specification" ([Nix 2.36.0 manual, `nix flake`](https://nix.dev/manual/nix/latest/command-ref/new-cli/nix3-flake.html)).
In the manual's example, `locked` holds both a commit `rev` and a `narHash`, the hash "specifying the expected contents of the tree in the Nix store".
npm's `package-lock.json` gives each package its `version` and an `integrity` value, "A `sha512` or `sha1` Standard Subresource Integrity string for the artifact that was unpacked in this location" ([npm docs](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json)).
Its `packages` object "maps package locations to an object containing the information about that package", and "The root project is typically listed with a key of `""`".
Each entry carries `dependencies` among other "fields from `package.json`", so the root entry holds the dependencies as the project's `package.json` states them.
The lockfile of `uv` "contains the exact resolved versions that are installed in the project environment" ([`uv`, project layout](https://docs.astral.sh/uv/concepts/projects/layout/)).
Inputs to a resolver are recorded too: when `uv` resolves with a dependency cooldown, "When using a `uv.lock` file, the timestamp is included in the lockfile" ([`uv`, Resolution](https://docs.astral.sh/uv/concepts/resolution/)).

The Global Biodiversity Information Facility (GBIF) records a filter with a download.
"A download request includes the download format and a filter for the required data in the form of a predicate" ([GBIF, API downloads](https://techdocs.gbif.org/en/data-use/api-downloads)).
Predicates combine through `and`, whose "sub-predicates must all be true", and `or`, for which "At least one of the sub-predicates must be true", so a request is a tree of conditions rather than one flat filter.
The download's metadata keeps that predicate beside its DOI: download `0086931-200613084148143`, DOI `10.15468/dl.sv8ge3`, returns a predicate of type `and` over two `equals` conditions, on `BASIS_OF_RECORD` and `OCCURRENCE_STATUS`, with 19,490,632 records ([GBIF API, download metadata](https://api.gbif.org/v1/occurrence/download/0086931-200613084148143)).

Others record the result.
A Quilt manifest entry is "(LOGICAL_KEY, PHYSICAL_KEYS, HASH, METADATA)" ([Quilt, Mental Model](https://docs.quilt.bio/mentalmodel)), and `Package.filter` "Applies a user-specified operation to each entry in the package", returning "A new package with entries that evaluated to False removed" ([Quilt, `quilt3.Package`](https://docs.quilt.bio/quilt-python-sdk/api-reference/package)).
The documented entry names files, and we found no place in it for the filter that chose them.
A Frictionless Data Resource carries `hash`, "The MD5 hash for this resource", and `sources`, a "List of data sources as for Data Package" ([Data Resource](https://datapackage.org/standard/data-resource/)), and we found no property for a filter or a query in version 2 of the standard.
Croissant 1.1 records a filter on files but not on records ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
A `FileSet` "may also specify inclusion / exclusion filters", as glob patterns in `includes` and `excludes`, and each `FileObject` may carry a `sha256`, a "Checksum for the file contents".
A `RecordSet` "describes a set of structured records", and we found no filter property for one.

The closest precedent we found for naming the reference data that resolved a license label is SPDX.
An SPDX 2.3 document has an optional `LicenseListVersion` field "to provide the version of the SPDX License List used" when the document was created, in the form `M.N` ([SPDX 2.3.1, clause 6.7](https://spdx.github.io/spdx-spec/v2.3.1/document-creation-information/)).
It names the list by version alone, and we found no digest beside it.

| Tool | What it records of the request | How it pins what resolved it |
| --- | --- | --- |
| DVC `dvc.lock` | Parameter keys and values | A content hash of each dependency and output |
| DVC import | The requested `rev` | `rev_lock`, an exact revision |
| Nix `flake.lock` | `original`, the input as written | `locked`, with a commit `rev` and a `narHash` |
| npm `package-lock.json` | The root entry's `dependencies`, copied from `package.json` | `version` and an `integrity` digest |
| `uv.lock` | The cooldown's timestamp | Exact resolved versions |
| GBIF download | The predicate, as a tree | A DOI that GBIF assigns to the download |
| Quilt manifest | Nothing found | A hash for each entry |
| Frictionless Data Resource | Nothing found | An optional `hash` for each resource |
| Croissant 1.1 | Glob patterns on files only | An optional `sha256` for each file |
| SPDX 2.3 | Not applicable | `LicenseListVersion`, a version only |
| Provsnap lock | Two parts, heading entries with their restrictions, and AIDs | The label registry as version and digest, and each AID's version and revision |

Provsnap follows Nix and DVC's import in pairing a readable name with an exact pin, here for the registry, and GBIF in placing each condition where it applies, here on each heading.
We expect the people who care to be drug-design groups whose permitted licenses differ by use, and anyone who must later show which registry decided what a label admitted.
We do not know how such groups filter PubChem by source today.
One such group is a team that may use noncommercial values for internal research but must keep a released benchmark to sources that allow redistribution.

## Considered Options

1. Two parts in one source, a restriction per heading entry, the registry as version and digest, bioactivities by an explicit AID list with a source filter, and a recipe table per part, with the window in `[source.select]` (chosen).
2. One selection mode per recipe: whole headings or named compounds, never both.
3. One source or label restriction for the whole selection.
4. The label registry recorded by its version alone.
5. The label registry recorded by its digest alone.
6. PubChem bioactivities left out of the selection until a later draft.
7. PubChem bioactivities selected by target now.
8. Flat keys in `[source.select]` for every part of a PubChem selection.
9. The window inside the table of named compounds.

Options 2 to 9 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
Two parts in one source let one recipe state a study's whole need from PubChem, and the union of their records is safe because the fetch path never changes an annotation record.
Recording the parts separately keeps the lock enough to plan the fetch again, so a planner can rebuild each part's requests from the lock alone.
The whole-heading part always reads whole headings, and the named-compound part keeps its compound IDs and, when it selects annotations, its own headings or its flag for all headings.
With a restriction on each heading entry, a recipe can admit a label or a source under one heading and not the next, and our census shows that the fitting choice differs between headings.
Recorded as version and digest, the registry meets two drivers that each alone would miss: the version names the registry release that resolved the labels, and the digest tells a reader whether a copy is that exact file.
It also gives `content` the form `licensing.registry` already has, so one reader and one comparison serve both.
This settles the question of [ADR 0024](0024-selection-recorded-in-the-lock.md): the registry is written neither as a provsnap release nor as a digest alone, but as its own version together with the digest of its file.
Writing the registry into `content` only for a label selection keeps every other snapshot ID independent of the registry, as [ADR 0017](0017-lock-in-three-parts.md) and [ADR 0029](0029-determinism-scope.md) require.
An explicit list of AIDs brings bioactivities into the specification now, with no dependence on the open question of target keys, and each AID's resolved version and revision is the pin that [ADR 0057](0057-pubchem-bioactivities.md) relies on.
The next draft of the lock specification covers the selection by heading, the link record sets, and named compounds.
For bioactivities it covers the record sets of deposited rows, of their compound links and target links, and of the bulk file's summary rows.
In the recipe we chose a table for each part, which mirrors the lock's parts.
We chose to keep the window in `[source.select]`, where an `rcsb` selection has it, although for `pubchem` it tests named compounds only.

### Rules

- One PubChem source in a recipe may combine a selection of whole headings with a selection of named compounds.
- In a recipe, whole headings sit in `[source.select]`, as strings or as tables that add restrictions, and named compounds and assays each have a table of their own, `[source.select.compounds]` and `[source.select.assays]`.
- The window of a PubChem selection stays in `[source.select]`, as for `rcsb`, and for `pubchem` it tests named compounds only.
- `content` records the two as separate parts.
  The whole-heading part holds its heading entries and the choice on linked compounds that [ADR 0024](0024-selection-recorded-in-the-lock.md) records.
  The named-compound part holds its compound IDs and, when it selects annotations, either its own heading entries or an explicit flag for all headings ([ADR 0035](0035-pubchem-fetch-paths.md)).
- The records of the two parts form one union.
  The union rests on the rule of [ADR 0035](0035-pubchem-fetch-paths.md) that an annotation record is the same whichever path produced it.
- The "(Complete)" variant annotations of named compounds are always read from the variant heading's pages, filtered to those compounds, whatever path serves their plain headings, so the selection is the same on every path.
  This overrides, for variants, the cheaper path that [ADR 0035](0035-pubchem-fetch-paths.md) gives named compounds.
- A writer reads PubChem's heading list once in a run, rejects a heading that the list lacks for its heading type with `recipe.invalid_selection`, and reads a variant exactly when the list holds it.
- A heading entry may carry a source filter, in the shape and on the key that [ADR 0059](0059-one-source-filter-for-every-source.md) sets, or a restriction to license labels; either governs that entry only.
  A restriction is never set once for a whole selection.
- A selection that restricts any heading entry to license labels records, in `content`, the registry that resolved the labels as `{version, sha256}`, the form of `licensing.registry`.
- A selection that uses no label records no registry in `content`, so the registry enters the snapshot ID only when a selection uses labels.
- The per-assay path of PubChem bioactivities is selected by an explicit list of AIDs.
  The list is an ID list in the sense of [ADR 0024](0024-selection-recorded-in-the-lock.md): normalized before it enters `content`, and never empty.
- The bulk path of PubChem bioactivities is selected by the same explicit list of AIDs, and the lock specification states the bound on that list: about 490,000 assays under the size cap of 64 MiB that the draft specification sets ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- Both bioactivity paths take the one optional source filter of the assays part ([ADR 0059](0059-one-source-filter-for-every-source.md)), under which the rows that ChEMBL deposited are included by default ([ADR 0057](0057-pubchem-bioactivities.md)).
- The lock records each AID of the per-assay path with its resolved version and revision.
- No PubChem bioactivity selection is made by target; a later record and a later draft of the lock specification decide that, after the research that [ADR 0057](0057-pubchem-bioactivities.md) asks for.
- The member names, record-set names, defaults, and accounting rules that carry out these rules are fixed by the lock specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)), not by this record.

### Consequences

- Good: a study that wants whole headings and a few named compounds writes one recipe and gets one lock.
- Good: the union cannot give one annotation two records, because its record is the same from either path.
- Good: a recipe can take each heading under the terms its use allows, for example `Caco2 Permeability`, all of it from DrugBank, beside toxicity headings restricted to sources that allow reuse.
- Good: a lock whose selection uses no label keeps a snapshot ID that a registry correction cannot change.
- Good: a misspelled heading stops the run, instead of selecting nothing.
- Good: a reader can tell from a label selection's lock which registry release resolved the labels, and whether an installed registry is the same file.
- Good: bioactivities enter the next draft with the record sets that [ADR 0057](0057-pubchem-bioactivities.md) decided, so its vectors and the blind verifier can cover them as soon as that draft is approved.
- Good: the recipe's tables mirror the lock's parts, so a reader finds each part in the same place in both.
- Bad: reading every heading for a few named compounds costs about 290 more pages, because the variant annotations come from the pages of PubChem's 89 variant headings.
- Bad: the bound on the AID list rules out a bulk selection of a whole large depositor, such as ChEMBL with its 1,953,598 assays ([ADR 0057](0057-pubchem-bioactivities.md)).
  That use of the bulk file waits for the reconsideration of a selection by key, before provsnap 0.1.
- Bad: a window in `[source.select]` reads as if it governed every part, while for `pubchem` it tests named compounds only, so the documentation has to say so.
- Bad: a reader must combine two parts to see everything that a PubChem source selected, and the accounting of `missing` has to cover both (see Open Questions).
- Bad: a recipe that wants the same restriction on every heading repeats it on each entry, unless the recipe gives a shorthand that normalization expands (see Open Questions).
- Bad: the snapshot ID of a label selection changes whenever the registry's digest does, even for an edit that touches no rule the selection used, such as a rule for another source.
  If the digest covers the file's bytes, as the draft specification's `licensing.registry` does, a changed comment counts too; whether a canonical form should be hashed instead is open (see Open Questions).
  [ADR 0017](0017-lock-in-three-parts.md) already accepts this cost for the version.
- Bad: a user who wants a target's assays must find the AIDs outside provsnap, and the lock records the list but not how it was found.
- Neutral: a restriction set per heading changes no request count, because a restriction filters the annotations read, not the pages.
- Neutral: the earlier records are unchanged; this record settles the question of ADR 0024 on how the registry is written and the question of ADR 0035 on named compounds beside headings.
- Risk: a registry edited without a new version gives two files with one version and two digests.
  The digest tells them apart in the lock, and the lock specification has to say what `sync` does when an installed registry matches the version but not the digest.
- Risk: a field that differs by path would break the union, so that one annotation would give two records under one identity.
  [ADR 0035](0035-pubchem-fetch-paths.md) asks whether its repaired flag is hashed for this reason, and its cross-path contract test is how we would notice.

### Confirmation

- Nothing checks these rules yet.
  The draft lock specification, its known-answer vectors, the blind verifier in `tests/oracle/`, and the recipe model in `src/provsnap/_core/recipe.py` still record a PubChem selection as compound IDs with `headings`, and have no bioactivity selection.
  The next draft of the specification will be revised to match this record, and until then they disagree with it.
- Once that draft is approved, its known-answer vectors are where the two parts, the heading entries, the registry member, and the AID list are checked, by `tests/oracle/test_vectors.py` and the blind verifier ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- When the recipe model is revised, `tests/unit/core/test_recipe.py` and `tests/unit/core/test_selection.py` will check the normalization of each part and the rejection of an empty AID list.
- The cross-path contract test of [ADR 0035](0035-pubchem-fetch-paths.md), which requires identical annotation records from both paths, is what makes the union safe; it arrives with the PubChem adapter.

## Pros and Cons of the Options

### Two Parts, a Restriction Per Heading, the Registry as Version and Digest, and Assays by ID

One source may hold a whole-heading part and a named-compound part, recorded separately, whose records form one union, and each heading entry may carry its own restriction.
A label selection records its registry as `{version, sha256}` in `content`, both bioactivity paths take an explicit AID list with an optional source filter, and the recipe writes each part in a table of its own.

- Good, because one recipe states a study's whole need from PubChem.
- Good, because each part keeps what its planner needs, so the lock alone plans the fetch again.
- Good, because a restriction sits where sources and licenses differ.
- Good, because the registry can be both found and checked.
- Good, because the bioactivity selection depends on no open research question.
- Bad, because a reader combines two parts, and the accounting must cover both.
- Bad, because a shared restriction repeats on each heading entry.
- Bad, because the digest makes a label selection's snapshot ID change with any edit to the registry that changes its digest, even one that touches no rule the selection used.
- Bad, because a user who starts from a target must find the AIDs outside provsnap.
- Bad, because the bound on the AID list rules out a bulk selection of a whole large depositor.
- Bad, because a window in `[source.select]` reads as if it governed every part.

### One Selection Mode Per Recipe

A PubChem source selects either whole headings or named compounds, and a recipe that wants both is two recipes.

- Good, because each selection has one shape, and no union is needed.
- Bad, because under the draft's rule of one source per recipe, a study that needs both gets two locks, which a paper must cite together and a reader must join.
- Bad, because it buys nothing on the hash, since the records are identical whichever path produced them.

### One Restriction for the Whole Selection

One list of sources or labels applies to every heading the selection names.

- Good, because a recipe that wants the same restriction everywhere states it once.
- Bad, because a restriction that suits one heading can drop another entirely: a filter to licenses that allow any use selects nothing from `Caco2 Permeability`, which only DrugBank supplies.
  A filter that admits the terms of DrugBank instead admits DrugBank under every selected heading it supplies, 12 of the 45 in our census.
- Bad, because a study that wants different terms for different headings would need two recipes and two locks, since the draft specification accepts each source once per recipe.

### The Registry by Its Version Alone

`content` names the registry by its version string, as SPDX names its license list.

- Good, because a version is short, readable, and names a registry release.
- Bad, because two files can carry one version, such as a registry edited without a new version, and the lock could not tell which one selected the records.
- Bad, because `licensing.registry` already carries a digest, so the two places would name a registry in two forms.

### The Registry by Its Digest Alone

`content` names the registry by the SHA-256 digest of its file.

- Good, because a digest names exactly one file.
- Bad, because a digest says nothing a person can read: neither which registry release it names nor which of two registries is newer.
- Bad, because, as for the version alone, the two places would name a registry in two forms.

### Bioactivities Left Until a Later Draft

The next draft covers annotations only, and a later draft adds bioactivities.

- Good, because the next draft is smaller and could be approved sooner.
- Bad, because the record sets that [ADR 0057](0057-pubchem-bioactivities.md) decided would have no vectors and no verifier coverage until then.
- Bad, because the shape of a PubChem selection would change twice, once per draft.

### Bioactivities Selected by Target Now

A recipe names a target, and provsnap resolves it to a list of assays.

- Good, because a study that starts from a target could name it directly.
- Bad, because the target keys disagree, 4,589, 4,627, and 6,572 assays for EGFR, so the choice of key changes what a recipe selects, and that choice is the open research question of [ADR 0057](0057-pubchem-bioactivities.md).
- Bad, because the lock would record a resolution from target to assays that depends on PubChem's current target mapping, which needs rules of its own.

### Flat Keys for Every Part

Every part of a PubChem selection is written as keys directly in `[source.select]`, with no table for named compounds or for assays.

- Good, because a recipe has one table for the selection, as an `rcsb` recipe does.
- Bad, because the recipe's keys would not mirror the lock's parts, so a reader maps each key to its part by its name.
- Bad, because the keys of named compounds and of assays would sit beside the heading entries, with nothing in the shape to keep them apart.

### The Window Inside the Table of Named Compounds

The window of a PubChem selection is written in `[source.select.compounds]`, beside the only part it tests.

- Good, because the window would sit with the part it tests, so no reader could take it to govern headings or assays.
- Bad, because the window of a PubChem selection would sit in another place than that of an `rcsb` selection.

## Open Questions and Further Research

- What are the member names and shapes of the two parts, the heading entries, the flag for all headings, the registry member, and each AID's version and revision?
  The recipe's tables are fixed above, and [ADR 0059](0059-one-source-filter-for-every-source.md) names the filter's member `sources`; the next draft of the lock specification proposes the rest, and its approval settles them (research priority: low).
- How does `missing` account for a union of two parts?
  Two cases need a stated outcome under the accounting rule of [ADR 0024](0024-selection-recorded-in-the-lock.md): a named compound that the whole-heading part also links, and a named compound that PubChem does not return.
  An AID that the source filter drops takes the reason `excluded_source` ([ADR 0059](0059-one-source-filter-for-every-source.md)) (research priority: medium).
- May one heading entry carry both a source filter and a label restriction, and if so, does an annotation have to meet both?
  May one heading appear in two entries, and may the flag for all headings carry a restriction?
  Does an entry's restriction also govern the "(Complete)" variant that provsnap reads with a plain heading ([ADR 0035](0035-pubchem-fetch-paths.md)), and may an entry name a variant directly?
  The next draft has to answer each (research priority: medium).
- Should the recipe offer a shorthand for a restriction shared by every heading, which normalization expands onto each entry before it enters `content`?
  A shorthand would shorten recipes without changing what a lock records (research priority: low).
- May a lock's `licensing.registry` differ from the registry that its label selection names, as when the same records are assessed again under a corrected registry?
  The two answer different questions, which registry chose the records and which assessed them, and the lock specification has to say whether they must agree when a lock is first written.
  [ADR 0017](0017-lock-in-three-parts.md) asks the same question, and this record leaves it open (research priority: medium).
- What does `sync` do when the installed registry differs from the recorded one, in version or in digest?
  [ADR 0024](0024-selection-recorded-in-the-lock.md) and [ADR 0026](0026-as-of-tiers.md) leave this open, and this record does not settle it; a rule that `sync` uses the recorded registry or stops with a typed error would (research priority: medium).
- Should the digest cover the registry file's bytes, or a canonical form of its rules, so that a change to a comment leaves a label selection's snapshot ID alone?
  The draft specification hashes the bytes for `licensing.registry`, and weighs a canonical form as its alternative (research priority: low).
- How does the bulk path apply its source filter, and does it record each AID with a version and a revision?
  It has to find each assay's DSN, the key of the filter, and list a dropped AID with `excluded_source`, and [ADR 0057](0057-pubchem-bioactivities.md) describes the bulk file as rewritten in place with no versions.
  The lock specification's draft proposes answers, which await approval (research priority: medium).
- Should the bulk bioactivity path also accept a selection by key, such as a depositor, instead of an explicit list of AIDs?
  Both paths keep the explicit list for now, and this question is reconsidered together with the research on selection by target, before provsnap 0.1 (research priority: medium).
- How should a selection by target resolve its keys?
  [ADR 0057](0057-pubchem-bioactivities.md) keeps this question, with the evidence that the gene ID, the gene symbol, and the protein accession give different assay lists, and a later record answers it (research priority: high).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record adds to the earlier ones instead of editing them.
- [ADR 0014](0014-toml-recipes.md): recipes in TOML, read strictly, which hold the tables of a PubChem selection.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the lock specification and its vectors, which fix the member names, defaults, and accounting that this record leaves to them.
- [ADR 0017](0017-lock-in-three-parts.md): `content` and `licensing`, and the exception that puts a label selection's registry in `content`; its question on whether `licensing` must use the selection's registry stays open.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection recorded in the lock; this record settles its question on how the registry is written, and leaves its question on `sync` under another registry open.
- [ADR 0025](0025-date-window-semantics.md): the date window; this record settles in part its question on how a window applies to a PubChem selection by heading, since for `pubchem` the window tests named compounds only.
- [ADR 0026](0026-as-of-tiers.md): the tiers, whose question on `sync` under another registry stays open.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): the size cap of the draft specification, which bounds the list of AIDs.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID depends on, which includes the registry only for a label selection.
- [ADR 0030](0030-license-engine.md): the license engine, its registry, and the curated labels that a heading entry may restrict to.
- [ADR 0035](0035-pubchem-fetch-paths.md): the fetch paths and identical annotation records that make the union safe; this record settles its question on named compounds beside headings, by a second part in a table of its own.
  It also narrows the cheaper path of named compounds, whose variant annotations always come from the variant pages.
- [ADR 0057](0057-pubchem-bioactivities.md): the per-assay path and its pins; this record selects assays by an explicit list and leaves its question on targets open.
  It also narrows the bulk path to that list, which rules out a whole-depositor bulk selection until a selection by key is decided.
- [ADR 0059](0059-one-source-filter-for-every-source.md): the source filter, with its shape and its key, which a heading entry and the list of assays carry in place of a restriction to named sources and a filter by depositor.

## References

1. [`dvc.yaml` Files](https://doc.dvc.org/user-guide/project-structure/dvcyaml-files).
   Iterative, DVC documentation.
   Accessed 2026-11-29.
2. [`import`](https://doc.dvc.org/command-reference/import).
   Iterative, DVC command reference.
   Accessed 2026-11-29.
3. [`nix flake`](https://nix.dev/manual/nix/latest/command-ref/new-cli/nix3-flake.html).
   Nix 2.36.0 Reference Manual.
   Accessed 2026-11-29.
4. [package-lock.json](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json).
   npm documentation, CLI version 10.
   Accessed 2026-11-29.
5. [Structure and files (the lockfile)](https://docs.astral.sh/uv/concepts/projects/layout/).
   Astral, uv documentation.
   Accessed 2026-11-30.
6. [Resolution](https://docs.astral.sh/uv/concepts/resolution/).
   Astral, uv documentation.
   Accessed 2026-11-29.
7. [API Downloads](https://techdocs.gbif.org/en/data-use/api-downloads).
   GBIF Technical Documentation.
   Accessed 2026-11-29.
8. [Occurrence download `0086931-200613084148143`](https://api.gbif.org/v1/occurrence/download/0086931-200613084148143).
   GBIF API, download created 2020-10-19, DOI 10.15468/dl.sv8ge3.
   Accessed 2026-11-29.
9. [Mental Model](https://docs.quilt.bio/mentalmodel).
   Quilt documentation, undated.
   Accessed 2026-11-29.
10. [quilt3.Package](https://docs.quilt.bio/quilt-python-sdk/api-reference/package).
    Quilt Python SDK API reference, undated.
    Accessed 2026-11-29.
11. [Data Resource](https://datapackage.org/standard/data-resource/).
    Frictionless Data, Data Package Standard v2.
    Accessed 2026-11-29.
12. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, 2026-01-29.
    Accessed 2026-11-29.
13. [Clause 6: Document Creation Information](https://spdx.github.io/spdx-spec/v2.3.1/document-creation-information/).
    The Linux Foundation, SPDX Specification v2.3.1.
    Accessed 2026-11-29.
