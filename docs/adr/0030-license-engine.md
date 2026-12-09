# ADR 0030: The License Engine

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

License facts and the rules that assign a license to each record are cited data in a registry that ships with provsnap.
A rule matches only by exact equality on declared key columns, so no rule can match more than its author read.
Each PubChem annotation source gets a curated, reviewed license label in that registry, matched exactly on `SourceName`, `LicenseNote`, and `LicenseURL`, and a recipe can restrict its PubChem selection to named labels, recorded with the registry version.
Each license fact has three states, one of them unknown, with no default, and the verdict for the whole set is a monotone function of its distinct licenses: `ok`, `ok-with-obligations`, or `blocked`.
Lock version 1 stores one verdict, for redistribution of the whole set as one merged dataset, under the conservative reading of share-alike, and every report says that counsel has not reviewed this reading and that provsnap gives no legal advice.
We chose this design for two reasons: a prototype showed that plausible pattern rules gave permissive licenses to content under restrictive terms, and license facts stored as booleans cannot say "unknown".

## Context and Problem Statement

Provsnap answers two license questions: which license each record carries, and what may be done with the whole set.
For the RCSB Protein Data Bank (RCSB PDB) and for ChEMBL, one license covers every record.
The [RCSB usage policy](https://www.rcsb.org/pages/usage-policy) states that PDB archive files are "available under the CC0 1.0 Universal (CC0 1.0) Public Domain Dedication", and that data from its application programming interfaces (APIs) are under the same license.
The [ChEMBL documentation](https://chembl.gitbook.io/chembl-interface-documentation/about) states that "The ChEMBL data is made available on a Creative Commons Attribution-Share Alike 3.0 Unported License".

PubChem differs: its [PUG-View documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view) says that PUG-View retrieves annotations collected from other sources, from depositors that include chemical vendors and journal publishers.
The National Center for Biotechnology Information (NCBI), on its [NCBI policies page](https://www.ncbi.nlm.nih.gov/home/about/policies/), says that "NCBI itself places no restrictions on the use or distribution of the data contained therein".
The same page adds that some who submitted the original data "may claim patent, copyright, or other intellectual property rights".
It names PubChem among the resources that "incorporate material contributed or licensed by individuals, companies, or organizations that may be protected by U.S.
and foreign copyright laws".
That contributed material reaches a PubChem record as annotations, and each annotation cites a reference with its own terms.
PubChem's [download guide](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/downloads.md) says that each contributing source "may provide explicit data license information", and asks users to check with that source "for the most current data licensing information".

Our probes on 2026-11-29 found that PubChem records these terms per source, not per annotation:

- In nine compound records with 1,745 references, the `LicenseNote` and `LicenseURL` of every reference equaled, after whitespace normalization, the license note and URL of the same source in [PubChem's table of its sources](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV).
- That table lists 1,146 sources, of which 239 contribute annotations; 55 of those 239 give neither a license note nor a license URL.
- Some license URLs are not license statements: eight of the 14 EPA sources point to an EPA privacy page, and MassBank Europe points to the GNU General Public License, a software license.
- Each `ANID` maps to exactly one source record, so one annotation carries the terms of one source ([ADR 0035](0035-pubchem-fetch-paths.md)).
- PubChem's fields can hide terms that vary inside a source.
  In MassBank, "All records include explicit license information" ([MassBank paper](https://doi.org/10.1093/nar/gkaf1193)), so its terms are set per record, while PubChem gives MassBank Europe one URL.
- Our census of 32 drug-design headings found 34 sources; by annotation, 30.1% are reusable for any purpose, 3.1% share-alike, 33.1% noncommercial or custom, and 33.7% under terms PubChem does not state.
  Three sources that state nothing, Sanford-Burnham, SangsterLogP, and the IUPAC Digitized pKa Dataset, decide most of `Solubility`, `LogP`, and `Dissociation Constants`.

PubChem's bioactivity depositors raise the same question per depositor: of 144 depositors with live assays, 11 state a license or terms ([ADR 0057](0057-pubchem-bioactivities.md)).

A prototype applied plausible rules to the license notes of one real PubChem record, the PUG-View record for aspirin (CID 2244), and produced these results, which are our own measurements:

- The record cites 293 references, of which 164 carry a `LicenseNote`, with 43 distinct texts; 56 carry only a `LicenseURL`; and 73 carry neither.
- The notes are prose, such as `Data: CC-BY 4.0; Code (hosted by ECI, LCSB): Artistic-2.0` and `CCZero`.
- A regular expression for CC BY (Creative Commons Attribution), with no anchors, matched 12 distinct notes, among them `Attribution-NonCommercial-NoDerivs 3.0 Unported` and the text of the Open Database License, and so assigned a permissive license to content under restrictive terms.
- A "public domain" pattern matched notes that begin "Unless otherwise noted".
- Four notes matched more than one rule, so a first-match-wins engine would depend on rule order.

Our first design had two further problems: it stored license facts as booleans, which cannot say "unknown", and it folded the verdict in ordered steps, which invites an implementation whose result depends on order.

Two legal points are unsettled: whether a merged dataset that holds share-alike rows is an adaptation, and whether share-alike and noncommercial rows can share a distributed set.
On the first point, the [CC BY-SA 3.0 legal code](https://creativecommons.org/licenses/by-sa/3.0/legalcode) says that "A work that constitutes a Collection will not be considered an Adaptation".
It also says that an Adaptation may be distributed only under the same license, a later or ported version of it, or a license that Creative Commons designates as compatible.
So far there is no such license outside Creative Commons ([Creative Commons, compatible licenses](https://creativecommons.org/share-your-work/licensing-considerations/compatible-licenses/)).
The [Creative Commons FAQ](https://creativecommons.org/faq/) says that including material in a collection "does not change the license applicable to the original material".
It also says that when remixing ShareAlike content, "your adapter's license must be the same license as the license on the material you are adapting".
The [Creative Commons wiki page on data](https://wiki.creativecommons.org/wiki/Data) adds two points that pull the other way.
The first is that "Facts are not subject to copyright".
The second is that under the version 3.0 licenses, compliance with "the license restrictions and conditions" is not required where database rights, but not copyright, are implicated.
Whether a table that merges ChEMBL rows with other rows is a collection, an adaptation, or neither depends on facts and on jurisdiction, and no tool can settle it.

On the second point, the [CC license compatibility chart](https://wiki.creativecommons.org/wiki/Wiki/cc_license_compatibility) states that a work under Attribution-ShareAlike cannot be mixed with one under Attribution-NonCommercial-ShareAlike, because the first requires a license that permits commercial use and the second forbids it.

## Decision Drivers

- No rule can match a license note its author did not read.
- Unknown never reads as permission, at any step.
- The license of a record and the verdict of a set are fully specified, so two implementations agree.
- The verdict does not depend on the order of records, rules, or licenses.
- Every license fact cites the provider statement it rests on, with the date it was read.
- A later legal opinion changes data, not code, and does not change the snapshot ID.
- The core stays small and pure, with no heavy dependency.
- Provsnap reports license facts and gives no legal advice, and says so.

## Prior Art and Market

The first group of prior art is license scanners for code.
[ScanCode Toolkit](https://raw.githubusercontent.com/aboutcode-org/scancode-toolkit/develop/README.rst) detects "licenses, copyrights, package manifests, direct dependencies, and more" in source and binary files, by "a full comparison … between a database of license texts and your code".
Its [license detection](https://scancode-toolkit.readthedocs.io/en/latest/explanation/scancode-license-detection.html) uses "a (large) number of license texts and license detection 'rules' that are compiled in a search index".
Its [results](https://scancode-toolkit.readthedocs.io/en/latest/reference/scancode-cli/cli-basic-options.html) give a `detected_license_expression` and a version of it in Software Package Data Exchange (SPDX) form, plus `license_clues`, which "are mere license clues and not perfect detections".
Every ScanCode [output](https://scancode-toolkit.readthedocs.io/en/latest/reference/scancode-cli/cli-output-format-options.html) carries the notice "No content created from ScanCode should be considered or used as legal advice.
Consult an Attorney for any legal advice."

[FOSSology](https://www.fossology.org/features/), a second scanner for code, runs two scanners of its own: Nomos, which identifies licenses "using short phrases (regular expressions) and heuristics", and Monk, which "uses the Jaccard index as a text similarity metric".
Its key feature is "the user interface to review license findings", and it reuses review decisions for a file whose hash is unchanged.
Its [repository README](https://raw.githubusercontent.com/fossology/fossology/master/README.md) says "FOSSology does not give legal advice."

Policy engines work one step later, on the findings of a scanner.
The [OSS Review Toolkit evaluator](https://oss-review-toolkit.org/ort/docs/configuration/evaluator-rules), part of the toolkit known as ORT, applies "custom policy rules" to scan findings, written "in a Kotlin-based DSL" (a domain-specific language).
Its example rules recommend that "you consult your own legal when writing your own rules".
Its [license classifications](https://oss-review-toolkit.org/ort/docs/configuration/license-classifications) are a user-defined YAML file keyed by SPDX identifiers, and "ORT does not enforce any semantics on categories".
The [REUSE project](https://reuse.software/faq/) stops short of policy: it declares licensing metadata, says "nothing here is legal advice", and states that it "does not help you resolve license compatibility".

ScanCode and ORT both name licenses by SPDX identifiers.
The [SPDX License List](https://spdx.org/licenses/), version 3.29.0, covers licenses "used in free and open or collaborative software, data, hardware, or documentation", including `CC0-1.0`, `CC-BY-4.0`, `CC-BY-SA-3.0`, `CC-BY-NC-4.0`, and `ODbL-1.0`.
[SPDX license expressions](https://spdx.github.io/spdx-spec/v2.3.1/SPDX-license-expressions/) combine identifiers with `AND`, `OR`, and `WITH`, and allow user-defined references of the form `LicenseRef-[idString]`.
Provsnap gives each record exactly one license ID, either from the SPDX list or a `LicenseRef-` ID, and uses no expressions; its two reserved IDs, `LicenseRef-provsnap-unverified` and `LicenseRef-provsnap-conflict`, follow the `LicenseRef-` form.

For data rather than code, the Data Provenance Initiative ([Longpre et al., 2023](https://arxiv.org/abs/2310.16787), an arXiv preprint whose peer-reviewed version appeared in [Nature Machine Intelligence in 2024](https://doi.org/10.1038/s42256-024-00878-8)) audited dataset licensing in practice, across 44 fine-tuning data collections made of 1,858 datasets.
It found "license omission of 70%+ and error rates of 50%+" on widely used hosting sites.
Its re-annotation found that "66% of analyzed Hugging Face licenses were in a different use category, often labeled as more permissive than the author's intended license".
It also reports that GitHub, Hugging Face, and Papers with Code "label license use cases too permissively in 29%, 27%, and 16% of cases respectively".
The paper and the [initiative's repository](https://raw.githubusercontent.com/Data-Provenance-Initiative/Data-Provenance-Collection/main/README.md) both state that their output "does NOT constitute legal advice".
That audit is published evidence of a similar failure to the one our prototype found: license labels that are missing or more permissive than the source's own terms.

| Tool | What it classifies | How it matches | An unrecognized text | Legal-advice statement |
| --- | --- | --- | --- | --- |
| ScanCode Toolkit | License texts, notices, and references in files | Indexed license texts and rules; reports clues separately | Reported as a clue, not a detection | "No content created from ScanCode should be considered or used as legal advice" |
| FOSSology | Licenses in uploaded files | Regular expressions and heuristics (Nomos); text similarity (Monk); human review | Nomos returns an unclassified license or a family | "FOSSology does not give legal advice" |
| OSS Review Toolkit | Scan findings against a policy | Rules in a Kotlin DSL over user-defined categories | Up to the user's rules | Example rules advise consulting your own legal counsel |
| Data Provenance Initiative | Licenses of AI training datasets | Expert re-annotation | Recorded as unspecified | "NOT Legal Advice" |
| provsnap | License notes of provider records | Exact equality on declared key columns, against cited rules | `LicenseRef-provsnap-unverified`, which blocks redistribution | Every report and export says counsel has not reviewed the reading and provsnap gives no legal advice |

ScanCode and FOSSology classify long license texts in files, where an approximate match against a known text is useful and a human reviews the result.
Provsnap classifies short provider statements attached to records, where a near match is the failure the prototype showed, and where no human reviews each run.
From the scanners we borrow the human review step, in the form of rules a person writes after reading the statement, and we leave out approximate matching.

Share-alike and noncommercial terms, which the engine must handle, appear in scientific databases that provsnap's users combine.
Besides ChEMBL's CC BY-SA 3.0, the [DrugBank release page](https://go.drugbank.com/releases/latest) says its datasets "are released under a Creative Common's Attribution-NonCommercial 4.0 International License", with a separate CC0 dataset, Open Data.
The [CC BY-NC 4.0 legal code](https://creativecommons.org/licenses/by-nc/4.0/legalcode) defines noncommercial as "not primarily intended for or directed towards commercial advantage or monetary compensation", and its database clause grants extraction only for noncommercial purposes.
Creative Commons itself does not recommend its noncommercial (NC) or no-derivatives (ND) licenses for databases "intended for scholarly or scientific use" ([CC wiki on data](https://wiki.creativecommons.org/wiki/Data)).

Dataset metadata records licenses at a coarser grain than provsnap does: the [Croissant 1.1 specification](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html) requires a dataset-level `license` property, which may hold several values and should be "the URL of a known license, e.g., one of the licenses listed at https://spdx.org/licenses/".

The people who need answers to the two license questions above are pharmaceutical and biotech groups that ship models or datasets.
These groups need to know whether a training or benchmark set holds share-alike or noncommercial rows before it leaves the company.
Data publishers and benchmark organizers need a count of rows by license that adds up.
Today such groups rely on manual review of each source's terms.
None of the tools above assigns licenses to individual records of a scientific database, which is the gap the engine fills.

## Considered Options

1. Exact-match rules as cited data, three-state facts, and a monotone verdict over one mode (chosen).
2. Regular-expression rules, with careful review.
3. An SPDX matcher such as ScanCode.
4. More than one stored verdict, such as one for internal use.
5. Boolean license facts folded in ordered steps, as in our first design.

## Decision Outcome

We chose option 1.
Exact matching guarantees by construction that unknown never defaults to permissive: a note no person has read and cited matches no rule, so its record is unverified.
A verdict defined as a join over an order of restrictiveness is independent of order and can be tested exhaustively, and the three-state facts carry "unknown" through to that verdict instead of hiding it.
Because PubChem records terms per source, one reviewed label per source covers every annotation for which PubChem's fields are the source's only terms, so the 239 annotation sources bound most of the work.
A source such as MassBank Europe, whose records carry licenses of their own, needs a reviewer to decide whether one label is safe.
The cost is that a PubChem annotation row stays unverified until a person has reviewed and labeled its source.

### Rules

- License facts and assignment rules are data in a registry that ships with provsnap, not code.
  Every rule cites the provider statement it rests on, `statement_url`, and the date someone last read it, `checked_on`.
  A registry lint fails on a rule that lacks either.
- A rule names a record set, one license ID, and the value it requires in each key column that the registry declares for that record set.
  For PubChem annotations the key columns are `SourceName`, `LicenseNote`, and `LicenseURL`.
- Each PubChem annotation source gets a curated license label as it is reviewed: a rule that a person has checked against the source's own statement, shipped with provsnap as data in the registry.
  The rule cites that statement and its reading date like any other.
- Each PubChem bioactivity depositor gets a curated label in the same way.
  Federal screening depositors that state no license are labeled public domain, each label citing the depositor's own statement, and other depositors that state no license stay unverified until reviewed ([ADR 0057](0057-pubchem-bioactivities.md)).
- A recipe may restrict a PubChem annotation selection to license labels, the license IDs that the registry's rules assign.
  The lock records each label with the registry version it was resolved against ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
- A rule matches a key by exact equality in every key column, after trimming whitespace.
  Patterns are not available in lock version 1.
- The loader rejects a registry in which two rules of one record set can match the same key.
- A record has one or more keys, each with a value for every key column.
  A key that is not an object is rejected with `record.column_mismatch`.
- A record gets a license only when every key matches a rule and all the matched rules name one license.
  It gets `LicenseRef-provsnap-conflict` when matched rules disagree, and a conflict is reported before an unmatched key.
  Otherwise, it gets `LicenseRef-provsnap-unverified`.
- A record set with no key column has one rule for all its records.
- These assignment rules are part of the lock specification, so a record's license never depends on an unspecified procedure.
- A license ID absent from the registry is unverified, and so is the conflict ID.
  An unknown license or fact is never read as permission.
- `_license` is a non-nullable column, written only by the tagging step.
- Each license fact has three states, one of them unknown, and no default.
  A missing fact fails when the registry loads.
- The verdict is `ok`, `ok-with-obligations`, or `blocked`.
  It is a function of the set of distinct license IDs and the registry, defined as a join over an order of restrictiveness.
  The join makes it commutative, associative, idempotent, and monotone: adding a license never makes it more permissive.
- Lock version 1 stores one verdict, for redistribution of the whole set as one merged dataset.
- A lock that lists an unverified or conflicting license carries the reason `unverified`, so it is never `ok`.
- The export gate tests that redistribution is allowed, never that it is not forbidden.
- The engine applies the conservative reading: a merged dataset that holds share-alike rows is an adaptation, so share-alike reaches it, and share-alike and noncommercial rows never share a distributed set.
- Every license report and export states that counsel has not reviewed this reading, and that provsnap reports license facts and gives no legal advice.

### Consequences

- Good: no rule can match more than its author read, and every mapped note is one that a person has seen, with a citation.
- Good: a later legal opinion relaxes the reading by changing rules, not code.
  The assessment is in the lock's `licensing` part, so such a change alters the licensing ID and not the snapshot ID ([ADR 0017](0017-lock-in-three-parts.md)).
  The exception is a selection restricted by license label, whose `content` names the registry version it was resolved against, so a new registry gives it a new snapshot ID ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
- Good: the oracle table of pairs decides every set, and every subset is checked exhaustively while the registry holds at most 16 licenses.
- Good: one reviewed label covers every annotation of its source where PubChem's fields are its only terms, and a recipe can keep only the annotations whose labels its user may redistribute.
- Bad: 239 annotation sources and 144 bioactivity depositors need a reviewed label each, and a source without one leaves its rows unverified.
  Which sources are labeled by 0.1, and in what order, is open; our working plan, not a rule, starts with the sources of the drug-design headings.
- Bad: a source whose license URL points to a page that is not a license, such as a privacy page, needs a reviewer to find its real terms, and the label cites what the reviewer read.
- Bad: a note that differs from a mapped note by one character inside the text, such as a changed version number, is unverified until a person reads it and adds a rule.
  A source that changes its note or URL in PubChem's source table therefore loses its label until we review it again, which is the intended behavior.
- Bad: the conservative reading may block a set that counsel would allow, for example where share-alike reaches only facts that are not subject to copyright.
- Risk: a provider changes its terms and a rule goes stale.
  The `freshness` task warns when a rule's `checked_on` date is more than 180 days old ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), and a scheduled cross-check of the registry against Bioregistry is planned beside it, run locally at milestone boundaries.
- Risk: a person writes a wrong rule.
  The citation on every rule lets a reviewer check it against the provider's statement.
- Risk: a source whose own records carry varying licenses, such as MassBank, gets one label that is too permissive for some of its records.
  The reviewer of such a source reads the source's own terms, not only PubChem's fields, and leaves the source unverified when one label would overstate them.
- Three points stay open: the registry's file format, including how its citation members are spelled; which PubChem sources are labeled by 0.1, and in what order; and how the computed data that PubChem itself provides is labeled.

### Confirmation

- Property tests check that the verdict ignores order, is idempotent, and is monotone.
  An oracle table, which we review, gives the expected verdict for every pair of registry licenses, and the engine is checked on every subset while the registry holds at most 16 licenses.
  On `dev`, `tests/property/test_core_licensing.py` does this for a test registry of 14 licenses, checking all 16,384 subsets against the table, and checks that an unknown fact never reads as permission and that the export gate opens only for redistribution that is allowed.
- `tests/property/test_oracle_licensing.py` compares `src/provsnap/_core/licensing.py` with the independent verifier on verdicts, license assignments, keys with Unicode whitespace, keys that are not objects, and registry loading ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- The lock specification's known-answer vectors cover assignment, registry loading, and the verdict.
- A registry lint will fail when a PubChem annotation-source label lacks its citation or its reading date, as for any rule.
- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` select PubChem annotations per compound and have no label restriction; both will be revised to match this record and [ADR 0035](0035-pubchem-fetch-paths.md).
- A test that feeds the 43 observed notes through the registry, as a fixture of reference metadata with no annotation text, and expects every note without a rule to be unverified, arrives with the PubChem rules.
- The `freshness` task does not exist yet on `dev`; it arrives with the first registry rules.

## Pros and Cons of the Options

### Exact-Match Rules, Three-State Facts, and a Monotone Verdict

The Rules above.

- Good, because a rule cannot match a note its author did not read, so a restricted note never gets a permissive license by accident.
- Good, because overlap is rejected when the registry loads, so rule order cannot matter.
- Good, because "unknown" is a state of every fact, and it reaches the verdict instead of defaulting.
- Good, because the verdict is a join, so it can be checked exhaustively and two implementations agree.
- Bad, because every distinct note needs its own rule, which is more rules than patterns would need.
- Bad, because sources without rules stay unverified, so reports for PubChem annotations will show many unverified rows at first.

### Regular-Expression Rules, with Careful Review

Rules that match license notes by pattern, reviewed before they are added.

- Good, because one pattern covers many spellings of one license, so fewer rules are needed.
- Bad, because on a single record, a plausible rule gave CC BY to noncommercial and no-derivatives notes, and several notes matched more than one rule.
- Bad, because review checks the notes the reviewer has seen, while a pattern also matches notes that appear later.
- Bad, because overlapping patterns make the result depend on rule order, and four notes on one record already matched more than one rule.

### An SPDX Matcher Such as ScanCode

Classify each note with a license detector.

- Good, because the detector knows hundreds of licenses and many spellings of each.
- Bad, because it is built for license texts, not one-line provider statements.
- Bad, because it reports approximate matches and clues that need a human to review them, which a run cannot do.
- Bad, because it would add a heavy dependency to the core.

### More than One Stored Verdict, Such as One for Internal Use

Store a verdict for each mode, such as redistribution and internal use.

- Good, because a user who never redistributes would see a verdict that fits their use.
- Bad, because each would need its own member in the lock, which is a new lock version, and we chose one verdict for version 1.
- Bad, because a second verdict invites a reader to present the more permissive one in place of the redistribution verdict.

### Boolean License Facts Folded in Ordered Steps

Our first design: each fact true or false, and the verdict folded step by step.

- Good, because it is simple to write.
- Bad, because a boolean cannot say "unknown", so a missing fact becomes a silent default.
- Bad, because an ordered procedure invites an implementation whose result depends on the order of records or steps.

## Open Questions and Further Research

- Is a merged dataset that holds share-alike rows an adaptation, and can share-alike and noncommercial rows share a distributed set?
  The Creative Commons wiki says that facts are not subject to copyright and that version 3.0 conditions do not attach where only database rights are involved.
  That suggests that the conservative reading may block more than the licenses require for factual tables.
  A written opinion from counsel, covering at least CC BY-SA 3.0 (ChEMBL) merged with CC0 and CC BY data in the United States and the European Union, would let us relax the rules by data (research priority: high).
- Which PubChem sources are labeled by 0.1, and in what order?
  Every annotation source and bioactivity depositor gets a curated label as it is reviewed, and our working plan starts with the 34 sources of the drug-design headings.
  First among them are Sanford-Burnham, SangsterLogP, and the IUPAC Digitized pKa Dataset, which state nothing and decide most of three headings.
  Ranking the remaining sources by annotation count, and the depositors by row count, would order the rest (research priority: high).
- Which statements can label the federal screening depositors of PubChem's bioactivities?
  A census of depositors and their published terms is open ([ADR 0057](0057-pubchem-bioactivities.md)) (research priority: high).
- How should the computed data that PubChem itself provides be labeled?
  Our first design used `LicenseRef-NCBI-public-domain`, which is stronger than NCBI's own wording that "NCBI itself places no restrictions" while some who submitted data "may claim" rights; the label stays open (research priority: high).
- What is the registry's file format, including how `statement_url` and `checked_on` are spelled, and should it have its own specification?
  Until that format is written, the assignment rules are specified and the file that carries them is not (research priority: medium).
- Should a later lock version store a verdict for a second mode, such as internal use, and how would a reader be kept from presenting it in place of the redistribution verdict?
  A user study of what evaluating companies need from the report would decide it (research priority: medium).
- How would a user-supplied overlay of the registry, recorded by digest in `licensing`, interact with the verdict and with bundles?
  Such an overlay is the natural way to cover a plugin's source ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)), and it is not part of 0.1 (research priority: medium).
- How good is Bioregistry's license data for our three sources, which the planned cross-check compares with our rules?
  A comparison of its entries for the RCSB PDB, PubChem, and ChEMBL with our rules would show whether the cross-check can catch a stale rule between readings (research priority: low).

## Related Decisions

- [ADR 0006](0006-data-is-never-apache-licensed.md): the licenses of our own data files, which this engine does not assign.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 3 for a blocked license verdict, and the error conditions such as `record.column_mismatch`.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification and the independent verifier that the assignment rules are part of.
- [ADR 0017](0017-lock-in-three-parts.md): the lock's `licensing` part, hashed into the licensing ID and not the snapshot ID.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection, where a restriction to license labels is recorded.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): why a second stored verdict would need a new lock version.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): third-party adapters, whose records stay unverified without built-in rules.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem annotation records whose sources the labels cover.
- [ADR 0038](0038-bundle-verification.md): bundles, which carry only records whose license allows redistribution.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gates, including the `freshness` task.
- [ADR 0057](0057-pubchem-bioactivities.md): the PubChem bioactivity depositors that the labels cover.

## References

1. [RCSB PDB: Usage Policies](https://www.rcsb.org/pages/usage-policy).
   RCSB Protein Data Bank, no date on the page.
   Accessed 2026-11-28.
2. [About, ChEMBL Interface Documentation](https://chembl.gitbook.io/chembl-interface-documentation/about).
   ChEMBL team, EMBL-EBI.
   Accessed 2026-11-28.
3. [PUG View](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view).
   PubChem, NCBI, last updated 2026-09-15.
   Accessed 2026-11-28.
4. [Policies and Disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/).
   National Center for Biotechnology Information, no date on the page.
   Accessed 2026-11-28.
5. [Attribution-ShareAlike 3.0 Unported, legal code](https://creativecommons.org/licenses/by-sa/3.0/legalcode).
   Creative Commons.
   Accessed 2026-11-28.
6. [Frequently Asked Questions](https://creativecommons.org/faq/).
   Creative Commons.
   Accessed 2026-11-28.
7. [Data](https://wiki.creativecommons.org/wiki/Data).
   Creative Commons wiki, last edited 2019-10-23.
   Accessed 2026-11-28.
8. [CC license compatibility](https://wiki.creativecommons.org/wiki/Wiki/cc_license_compatibility).
   Creative Commons wiki, last edited 2013-05-31.
   Accessed 2026-11-28.
9. [ScanCode Toolkit README](https://raw.githubusercontent.com/aboutcode-org/scancode-toolkit/develop/README.rst).
   nexB Inc.
   and others, AboutCode, `develop` branch.
   Accessed 2026-11-28.
10. [ScanCode license detection](https://scancode-toolkit.readthedocs.io/en/latest/explanation/scancode-license-detection.html).
    nexB Inc.
    and others, ScanCode Toolkit documentation.
    Accessed 2026-11-28.
11. [Basic options](https://scancode-toolkit.readthedocs.io/en/latest/reference/scancode-cli/cli-basic-options.html).
    nexB Inc.
    and others, ScanCode Toolkit documentation.
    Accessed 2026-11-28.
12. [ScanCode output formats](https://scancode-toolkit.readthedocs.io/en/latest/reference/scancode-cli/cli-output-format-options.html).
    nexB Inc.
    and others, ScanCode Toolkit documentation.
    Accessed 2026-11-28.
13. [Features](https://www.fossology.org/features/).
    FOSSology Workgroup, a Linux Foundation project.
    Accessed 2026-11-28.
14. [FOSSology README](https://raw.githubusercontent.com/fossology/fossology/master/README.md).
    FOSSology contributors, `master` branch.
    Accessed 2026-11-28.
15. [Evaluator Rules](https://oss-review-toolkit.org/ort/docs/configuration/evaluator-rules).
    The ORT Project.
    Accessed 2026-11-28.
16. [License Classifications](https://oss-review-toolkit.org/ort/docs/configuration/license-classifications).
    The ORT Project.
    Accessed 2026-11-28.
17. [Frequently Asked Questions](https://reuse.software/faq/).
    Free Software Foundation Europe, REUSE project.
    Accessed 2026-11-28.
18. [SPDX License List](https://spdx.org/licenses/).
    The Linux Foundation, SPDX project, version 3.29.0, 2026-09-16.
    Accessed 2026-11-28.
19. [Annex D: SPDX license expressions](https://spdx.github.io/spdx-spec/v2.3.1/SPDX-license-expressions/).
    The Linux Foundation, SPDX Specification v2.3.1.
    Accessed 2026-11-28.
20. [The Data Provenance Initiative: A Large Scale Audit of Dataset Licensing & Attribution in AI](https://arxiv.org/abs/2310.16787).
    Shayne Longpre, Robert Mahari, Anthony Chen, and others, arXiv:2310.16787v3, 2023-11-04.
    Accessed 2026-11-28.
21. [The Data Provenance Initiative README](https://raw.githubusercontent.com/Data-Provenance-Initiative/Data-Provenance-Collection/main/README.md).
    Data Provenance Initiative, `main` branch.
    Accessed 2026-11-28.
22. [Croissant Format Specification](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons Association, version 1.1, 2026-01-29.
    Accessed 2026-11-28.
23. [DrugBank Release Version 5.1.22](https://go.drugbank.com/releases/latest).
    DrugBank, 2026-06-27.
    Accessed 2026-11-28.
24. [Attribution-NonCommercial 4.0 International, legal code](https://creativecommons.org/licenses/by-nc/4.0/legalcode).
    Creative Commons.
    Accessed 2026-11-28.
25. [Compatible Licenses](https://creativecommons.org/share-your-work/licensing-considerations/compatible-licenses/).
    Creative Commons.
    Accessed 2026-11-28.
26. [A large-scale audit of dataset licensing and attribution in AI](https://doi.org/10.1038/s42256-024-00878-8).
    Shayne Longpre, Robert Mahari, Anthony Chen, Naana Obeng-Marnu, and others, Nature Machine Intelligence 6, 975-987, 2024-08-30.
    Accessed 2026-11-28.
27. [Downloading PubChem Data](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/downloads.md).
    PubChem, NCBI, last updated March 26, 2026.
    Accessed 2026-11-28.
28. [PubChem source table, CSV](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV).
    PubChem, NCBI, table as served on 2026-11-29.
    Accessed 2026-11-29.
29. [MassBank: an open and FAIR mass spectral data resource](https://doi.org/10.1093/nar/gkaf1193).
    Steffen Neumann et al., Nucleic Acids Research 54(D1):D601, 2026, published online 2025-11-11.
    Accessed 2026-11-29.
