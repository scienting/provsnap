# ADR 0059: One Source Filter for Every Source, Keyed on PubChem's DSN and ChEMBL's `src_id`, and None for the RCSB PDB

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

Every source whose records name a contributor takes one source filter, written `sources = { include = [...] }` or `sources = { exclude = [...] }` in a recipe and recorded in `content` as an object with both members, always present.
PubChem's filters and its license rules key on a source's DSN, the name under which PubChem tracks its data, and a recipe may write either the DSN or the current display name.
ChEMBL's filter keys on `src_id`, tested per query on a declared output column, and the RCSB PDB has none in lock version 1.
We chose keys that upstream does not change because PubChem's display names have changed over the years, and because its annotations and its assays name one source in two different ways.

## Context and Problem Statement

Two earlier records gave PubChem selections a way to keep or drop records by who contributed them.
[ADR 0057](0057-pubchem-bioactivities.md) let a recipe filter PubChem's assays by depositor, with the rows that ChEMBL deposited included by default.
[ADR 0058](0058-pubchem-selection-in-the-lock.md) let each heading entry carry a restriction to named sources, which [ADR 0035](0035-pubchem-fetch-paths.md) had defined by the `SourceName` of each annotation.
ADR 0057 did not say which name its depositor filter compares, no record noticed that annotations and assays name one source in two ways, and ChEMBL and the RCSB PDB had no such filter at all.
We decided that a source filter should be available for every source, not only for PubChem's assays, in one shape, and in the specification of lock version 1 before provsnap 0.1.
That decision left four questions: which field each source filters on, how a recipe spells the filter, what the lock records, and what a record with no value does.

PubChem names each source twice.
Its table of sources, as served on 2026-11-29, holds 1,146 sources, each with a display name, `Source Name`, and a `DSN` ([PubChem source table](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV)).
PubChem's deposition help of 2009 said that the name a depositor chooses for its data, which we read as today's `DSN`, "must be unique to PubChem" ([PubChem Deposition Help, archived 2009](https://webarchive.library.unt.edu/eot2008/20090116125321id_/http://pubchem.ncbi.nlm.nih.gov/deposit/deposit_help.html)).
It added: "Once you have chosen this name, you will not be able to change it because it is used to track all of your data in PubChem".
The display name has changed: PubChem's sources page of 2009 listed the NIH Chemical Genomics Center by the name `NCGC` ([PubChem Source Information, archived 2009](https://webarchive.library.unt.edu/eot2008/20090131105922id_/http://pubchem.ncbi.nlm.nih.gov/sources)), and today's table gives that DSN the display name `National Center for Advancing Translational Sciences (NCATS)`.
The current [PUG-REST documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md) does not mention the DSN, so its stability rests on the 2009 statement and on what the table shows.

PubChem's endpoints do not agree on which name they serve.
An annotation from PUG-View carries the display name as its `SourceName` ([ADR 0035](0035-pubchem-fetch-paths.md)), and all 34 sources in our census of drug-design headings matched a display name in the table byte for byte.
An assay's description carries the DSN: in our reads of 2026-11-30, the depositor of [AID 1726](https://pubchem.ncbi.nlm.nih.gov/rest/pug/assay/aid/1726/description/JSON) is `NCGC`, and that of [AID 720516](https://pubchem.ncbi.nlm.nih.gov/rest/pug/assay/aid/720516/description/JSON), whose display name is Tox21, is `824`.
PUG-REST's list of assay depositors, which "Returns a list of all current depositors (sources) of substances or assays" ([PUG-REST](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md)), gives display names, such as `Tox21`.
Of the 145 depositors in PubChem's [table of assay sources](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/assay/CSV), 105 have a DSN that differs from their display name, and of the 34 annotation sources in our census, 32 do; only ChEMBL and DrugBank match.
So a filter that compared whatever name each endpoint serves would test two vocabularies, and a depositor copied from PubChem's own list would match nothing for those 105 depositors.
In the table of 2026-11-29 the 1,146 DSNs are distinct, the display names are distinct even when letter case is ignored, and no string is the DSN of one source and the display name of another.

ChEMBL keys its sources by number.
Its schema documentation for release 37 describes `source.src_id` as an "Incremental numeric Identifier for each source" that "Does not auto-increment", and says that if a source is removed, "this should be left empty" ([ChEMBL 37 schema documentation](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/schema_documentation.txt)).
The same schema puts `src_id` on four tables, `activities`, `assays`, `compound_records`, and `docs`, and on `activities` it may be null.
ChEMBL warned in 2018 that an activity measurement, "the assay it was measured in", and its compound need no longer link to the same source or document ([ChEMBL blog](https://chembl.blogspot.com/2018/04/schema-changes-coming-in-chembl24.html)).
The names around the number change: ChEMBL 35 renamed source descriptions to a more consistent convention, so that source 20, `WHO-TDR Malaria Screening`, became `WHO Tropical Disease Research (TDR) Malaria Screening` ([ChEMBL 35 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_35/chembl_35_release_notes.txt)).
ChEMBL 36 changed the short name of source 13 from `USP/USAN` to `USAN` ([ChEMBL 36 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_36/chembl_36_release_notes.txt)).
Our reading of the release notes of ChEMBL 34 to 37 found no `src_id` reused or given to another source.
A ChEMBL selection is user SQL with declared output columns, run under the sandbox of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md), and the draft specification already gives each query a window that tests one declared column, the publication year that `public_year` names.

The RCSB PDB has no field that names a contributor in this sense.
The PDBx/mmCIF dictionary defines `deposit_site` as "The site where the file was deposited", one of seven enumerated sites ([wwPDB, `deposit_site`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_pdbx_database_status.deposit_site.html)), and calls its category "internal RCSB records to keep track of data processing and status of the entry" ([wwPDB, `pdbx_database_status`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Categories/pdbx_database_status.html)).
In our reads of 12 entries on 2026-11-30, `deposit_site` was null for all six legacy entries, such as `1CRN` and `4HHB`.
The RCSB's [Search API schema](https://search.rcsb.org/rcsbsearch/v2/metadata/schema) gives a search context to `pdb_format_compatible` but to neither site field, so neither can narrow a search.
Author names and funding organizations are free text, and of the 263,889 experimental entries counted on 2026-11-30, 118,804 (45%) name a funder and 12,353 (4.7%) a structural genomics project.
An author's ORCID is a structured identifier, which the Search API matches exactly, but only 74,967 entries (28%) carry one, and it names a person, not a contributor with curation or terms of its own.
And every entry carries one license: "Data files contained in the PDB archive are available under the CC0 1.0 Universal (CC0 1.0) Public Domain Dedication" ([wwPDB usage policies](https://www.wwpdb.org/about/usage-policies)).

The license registry adds one more consumer of PubChem's source names.
[ADR 0030](0030-license-engine.md) matches its PubChem annotation rules exactly on `SourceName`, `LicenseNote`, and `LicenseURL`, so a renamed source would fall out of its curated rule and become unverified.

So the question this record answers is which field each source's filter tests, and how a recipe and a lock write that filter so that it selects the same sources on every rebuild.

## Decision Drivers

- A filter recorded in a lock selects the same sources when the lock is rebuilt, even after upstream renames a source.
- One shape and one reading rule serve every source that has a contributor field.
- A verifier can check the filter against the records from the lock alone, wherever the records carry the tested value.
- The ChEMBL SQL sandbox of ADR 0036 stays as it is.
- A recipe author can write the name found on the source's own pages.
- A mistaken value fails loudly instead of selecting nothing, or excluding nothing, without a word.
- A filter exists only where a field names a contributor whose curation or terms differ from the next one's.

## Prior Art and Market

Data services that let users filter by contributor tend to filter on a stable key rather than a name.
GBIF's occurrence search takes `publishingOrg`, "The publishing organization's GBIF key (a UUID)", and `datasetKey`, "The occurrence dataset key (a UUID)" ([GBIF occurrence search API](https://techdocs.gbif.org/openapi/occurrence-search.json)).
Its download predicates include `in`, to "Specify multiple values to be compared", and `not`, a "Logical negation" ([GBIF, API downloads](https://techdocs.gbif.org/en/data-use/api-downloads)).
The same page gives `isNull`, which matches a field that "Has an empty (null) value", so a request states how it treats a missing value.
Crossref's REST API filters works by `member`, the "Crossref member ID of the member who owns the record" ([Crossref, REST API filters](https://www.crossref.org/documentation/retrieve-metadata/rest-api/rest-api-filters/)).

Tools that filter files offer both an include and an exclude list.
`huggingface_hub` gives `snapshot_download` the parameters `allow_patterns` and `ignore_patterns`, and says that "you can combine both to precisely filter your download" ([Hugging Face, Download files from the Hub](https://huggingface.co/docs/huggingface_hub/en/guides/download)).
Croissant 1.1 lets a `FileSet` "specify inclusion / exclusion filters", as glob patterns in `includes` and `excludes` ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).

SQL shows why a missing value needs a stated rule.
SQLite, which runs provsnap's ChEMBL queries, gives NULL as the result of `NOT IN` when the left operand is NULL and the list is not empty ([SQLite, SQL Language Expressions](https://www.sqlite.org/lang_expr.html)).
PostgreSQL's documentation says the same, and warns that the result "will be null, not true as one might naively expect" ([PostgreSQL 19, Row and Array Comparisons](https://www.postgresql.org/docs/current/functions-comparisons.html)).
A `WHERE` clause keeps a row only when its condition is true: "otherwise (i.e., if the result is false or null) it is discarded" ([PostgreSQL 19, Table Expressions](https://www.postgresql.org/docs/current/queries-table-expressions.html)).
So a clause `WHERE src_id NOT IN (37, 38)` also drops every row whose `src_id` is null.

| Tool | What a filter tests | Include and exclude | A record with no value |
| --- | --- | --- | --- |
| GBIF occurrence search and downloads | UUID keys of publishers and datasets | `in`, and `not` over any predicate | An explicit `isNull` predicate |
| Crossref works | The owning member's ID | Not stated in the cited docs | Not stated in the cited docs |
| `huggingface_hub` `snapshot_download` | File path patterns | Both, combined | Not applicable: every file has a path |
| Croissant 1.1 `FileSet` | File glob patterns | Both | Not applicable |
| SQL `NOT IN`, in SQLite and PostgreSQL | Any column | `IN` and `NOT IN` | `NOT IN` gives null, so `WHERE` drops the row |
| Provsnap source filter | PubChem's DSN and ChEMBL's `src_id` | One of the two | Passes an exclude list, fails an include list |

Provsnap follows GBIF and Crossref in filtering on the key that upstream keeps, and differs from the file filters in allowing only one list at a time.
We expect the people who care to be groups that must keep a measurement from being counted twice, such as rows that ChEMBL deposited in PubChem and that a recipe also reads from ChEMBL ([ADR 0057](0057-pubchem-bioactivities.md)).
They include groups that may use only sources whose terms they have reviewed.
We do not know how such groups filter PubChem or ChEMBL by source today.

## Considered Options

1. One filter shape for every source now, named `sources` everywhere, with PubChem keyed on the DSN and either name accepted in a recipe, ChEMBL tested per query on a declared column, and no filter for the RCSB PDB (chosen).
2. One shape now, with sources other than PubChem's assays added later.
3. A generic filter on any record field, run as a derivation.
4. PubChem keyed on the DSN, with a recipe allowed to write only the DSN.
5. PubChem keyed on the display name.
6. A ChEMBL filter that restricts the source tables before the query runs.
7. A ChEMBL restriction left to the query's own SQL.
8. An RCSB PDB filter on the deposit site.
9. The same shape, with PubChem's assays keeping the member name `depositors`.

Options 2 to 9 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
The DSN is the only PubChem name that PubChem said it would not change, and keying both PubChem filters on it gives annotations and assays one vocabulary, so a filter survives a rename.
Accepting the display name in a recipe lets an author copy the name shown on PubChem's pages, and recording only the DSN keeps the lock independent of that spelling.
ChEMBL's `src_id` has kept its meaning across the releases we read, while its descriptions and short names changed.
Testing it on a declared output column leaves the sandbox of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md) unchanged, and lets a verifier check every record against the filter from the lock alone.
No RCSB field names a contributor whose terms or curation differ: the site fields cannot narrow a search and are null for older entries; the fields of authors and funders are partial or free text; and every entry is CC0.
One member name, `sources`, lets one reading rule serve every filter.

### Rules

- Every source with a field that names a contributor takes the same source filter: PubChem's annotation sources, PubChem's assay depositors, and ChEMBL's sources.
- A recipe writes the filter as `sources = { include = [...] }` or `sources = { exclude = [...] }`.
  An empty list, or a table with both lists, is rejected.
- The lock records the filter as a member `sources` whose value is always present, as `{"include": [...] or null, "exclude": [...] or null}`, with string values.
- A value that upstream does not have is rejected when a lock is made from a recipe, and is drift on a rebuild ([ADR 0026](0026-as-of-tiers.md)).
- A record with no value passes a filter that excludes and fails a filter that includes.
- A restriction to license labels stays a list that only includes.
- The member is named `sources` wherever a filter stands, and where the lock gives a reason for a record that a source filter dropped, the reason is `excluded_source`.
- On PubChem, a filter is written on a heading entry and in the assays' table of the recipe ([ADR 0058](0058-pubchem-selection-in-the-lock.md)).
- A PubChem filter holds DSNs, and the lock records only DSNs.
  A recipe may write a DSN or a source's current display name, which the writer maps to a DSN through PubChem's source table, read once in a run.
- An annotation whose `SourceName` is not in that table has no value.
- The license registry's rules for PubChem sources match a source by its DSN ([ADR 0030](0030-license-engine.md)).
- A ChEMBL filter keys on `src_id`, and is stated per query.
  A query that states one names, as `source_column`, the declared output column that holds `src_id`, and the filter tests each row on that column, as the window tests its declared year column.
- The ChEMBL filter changes nothing in the rules on the SQL text, and a verifier checks every record against it from the lock alone.
- The RCSB PDB has no source filter in lock version 1.
- The member names, value forms, error codes, and order of tests that this record does not name are fixed by the lock specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).

### Consequences

- Good: a lock's PubChem filter selects the same sources after PubChem renames one, because the lock holds the DSN.
- Good: one source is spelled one way in a heading's filter and in the assays' filter, so one value restricts both.
- Good: two recipes that name one source by its DSN and by its display name give one `content`, and a rename upstream does not change a snapshot ID whose selection did not change.
- Good: a curated license rule for a PubChem source survives a rename of that source.
- Good: the ChEMBL filter needs no change to the security-critical sandbox, and the value it tests is a column of every record, so a verifier checks it without fetching anything.
- Good: a typo in a filter stops the run when the lock is made, rather than selecting nothing or excluding nothing.
- Bad: a PubChem filter depends on PubChem's source table at the time of the run, one more request and one more piece of upstream state.
  It needs the table for annotations always, because an annotation carries only its display name, and for assays whenever a recipe writes a display name or a value is checked.
- Bad: a ChEMBL filter is no stronger than a `WHERE` clause on the same column: rows from other tables that carry `src_id`, joined into a record, are not tested, although ChEMBL warns that they may come from other sources.
- Bad: a recipe author must declare and output the source column for a ChEMBL filter, one more declaration per query.
- Bad: `lock_version` fixes a lock's structure, and a change of structure is a new lock version ([ADR 0028](0028-lock-versioning-and-strict-reading.md)), so the RCSB PDB stays without a filter for all of lock version 1.
- Neutral: an annotation record keeps its `SourceName` exactly as served ([ADR 0035](0035-pubchem-fetch-paths.md)), so a rename still changes that record's hash, and `diff` reports a changed record rather than a source that left the selection.
- Neutral: a `sources` key on an `rcsb` selection is an unknown key, which the strict reading of a recipe rejects ([ADR 0014](0014-toml-recipes.md)).
- Neutral: the exclude rule for a record with no value differs from `NOT IN` in SQL, which drops such a row; a ChEMBL user who wants those rows gone writes the condition in SQL.
- Risk: the stability of the DSN rests on PubChem's statement of 2009 and on the table, not on a statement PubChem makes today.
  A DSN that a rebuild no longer finds is drift, so a change would be reported, and a written statement from PubChem would settle the point (see Open Questions).
- Risk: an annotation whose display name the source table lacks has no DSN, so no registry rule keyed on a DSN names its source, and under [ADR 0030](0030-license-engine.md) a record that no rule matches is unverified.
  Our census found no such annotation.

### Confirmation

- Nothing checks these rules yet.
  The committed draft of the lock specification, its vectors, the blind verifier in `tests/oracle/`, and the recipe model in `src/provsnap/_core/recipe.py` have no source filter.
  The next draft of the specification will be revised to match this record, and until then they disagree with it.
- Once that draft is approved, its known-answer vectors will check the filter's shape, the rejection of an empty list or of both lists, and the rule for a record with no value.
  The vector tests in `tests/oracle/test_vectors.py` and the blind verifier run them ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- When the recipe model is revised, `tests/unit/core/test_recipe.py` and `tests/unit/core/test_selection.py` will check the recipe spelling and the normalization of each filter.
- The mapping from display names to DSNs, and the check of each `src_id` against the pinned release, arrive with the PubChem and ChEMBL adapters, as contract tests that replay saved source tables.

## Pros and Cons of the Options

### One Filter Shape for Every Source Now, on Stable Keys

One member, `sources`, in one shape on every source with a contributor field, keyed on PubChem's DSN and ChEMBL's `src_id`, with none for the RCSB PDB.

- Good, because a filter survives a rename upstream.
- Good, because one reading rule serves every filter.
- Good, because a recipe author may write the name shown on PubChem's pages.
- Good, because the ChEMBL sandbox stays as it is, and a verifier checks every ChEMBL record.
- Bad, because a PubChem filter depends on PubChem's source table in each run.
- Bad, because the stability of the DSN rests on PubChem's statement of 2009.
- Bad, because a ChEMBL author declares and outputs one more column per filtered query.
- Bad, because the ChEMBL filter tests one column, not every row a record joins.
- Bad, because the RCSB PDB has no filter for all of lock version 1.

### One Shape Now, Other Sources Later

The shape is fixed now for PubChem's assays, and ChEMBL and the RCSB PDB gain the filter in a later lock version.

- Good, because the next draft of the specification is smaller.
- Bad, because a member added later changes a lock's structure, which is a new lock version ([ADR 0028](0028-lock-versioning-and-strict-reading.md)), so the other sources would wait for lock version 2.
- Bad, because a filter could be stated for some sources and not others, which a user must remember.

### A Generic Filter on Any Record Field, as a Derivation

A derivation filters any record set on any field after the fetch ([ADR 0027](0027-derivation-records.md)).

- Good, because one mechanism would cover every field and every source.
- Bad, because the excluded records would still be fetched, hashed, and held in the selection's record sets, and only the derivation would drop them.
- Bad, because a filter on who contributed a record would sit apart from the selection it narrows, so a reader of the selection would not see it.

### PubChem Keyed on the DSN, with Only the DSN in a Recipe

A recipe must write each source's DSN, so normalizing a recipe reads nothing from upstream.

- Good, because the recipe's text is the lock's value, with no lookup.
- Bad, because an author must find a DSN that PubChem's current documentation does not mention and that its list of assay depositors does not give.

### PubChem Keyed on the Display Name

Both PubChem filters compare display names, and each assay's DSN is mapped to its display name.

- Good, because the recipe's names are the ones PubChem's pages show.
- Bad, because a rename breaks a lock without a word: an include list then selects nothing from the renamed source, and an exclude list lets it back in.
- Bad, because the license registry's rules would become stale with each rename.

### A ChEMBL Filter That Restricts the Source Tables

Before the query runs, each table that carries `src_id` is replaced by a view that keeps only the rows of passing sources.

- Good, because no row of an excluded source reaches the query in any of the four tables.
- Bad, because it changes the sandbox of [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md), which would need its own record and new tests against hostile queries.
- Bad, because a verifier could not check the records against the filter, since a record need not carry any `src_id`.

### A ChEMBL Restriction Left to the SQL

The user writes the restriction in the query, which the lock records verbatim.

- Good, because nothing changes.
- Bad, because a reader cannot see the restriction without reading SQL, and ChEMBL would lack the filter that every other source with a contributor field has.

### An RCSB PDB Filter on the Deposit Site

A filter would test `deposit_site`, one of seven enumerated wwPDB sites.

- Good, because the values are enumerated.
- Bad, because the site says which wwPDB office received an entry, not whose curation or terms it carries, and every entry is CC0.
- Bad, because the field is null for legacy entries and cannot narrow a search, so every candidate would need its own metadata read.

### The Same Shape, Keeping `depositors` for Assays

The assays' filter keeps the name `depositors`, and other filters are named `sources`.

- Good, because the name matches the wording of ADR 0057.
- Bad, because two member names would serve one shape, and PubChem itself lists depositors as "depositors (sources)".

## Open Questions and Further Research

- How does a name become a DSN when the table is ambiguous?
  The next draft of the lock specification proposes that a name the table gives to two sources is rejected, and that an annotation whose display name belongs to two sources has no value.
  No such name is in the table today, and the draft's approval settles the point (research priority: low).
- What form does a ChEMBL value take, and what does a ChEMBL filter require of its column?
  The next draft proposes decimal digits with no leading zero, a hashed source column that may be nullable, and `recipe.invalid_selection` for every fault of a filter; its approval settles them (research priority: low).
- Does the filter come before a ChEMBL query's window, and what condition does a record that fails the filter raise?
  The next draft proposes that a dropped row is no candidate of the window and that a failing record is `record.invalid_value`; its approval settles them (research priority: low).
- Does PubChem still promise that a DSN never changes?
  Its current documentation does not mention the DSN, and a written answer from PubChem would replace the statement of 2009 (research priority: medium).
- How many ChEMBL activities have a null `src_id`, and so fail every include list?
  ChEMBL's web services refused to filter activities by `src_id` in our probe, and a count needs the full release, a heavy download (research priority: medium).
- Do the other key columns of the registry's PubChem rules, `LicenseNote` and `LicenseURL`, stay beside the DSN?
  This record changes only how a rule names its source; the registry's file format, open in [ADR 0030](0030-license-engine.md), would settle the rest (research priority: low).
- Should a later lock version give the RCSB PDB a filter, for example on the database of a computed structure model if provsnap reads such models?
  A field that names a contributor with its own terms would be the precondition (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record changes the key of the PubChem rules of ADR 0030 and the filter of ADR 0057 without editing them.
- [ADR 0014](0014-toml-recipes.md): the strict reading of a recipe, which rejects a `sources` key where no filter exists.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the lock specification and its vectors, which fix the details that this record leaves to them.
- [ADR 0017](0017-lock-in-three-parts.md): `content`, where each filter is recorded and so enters the snapshot ID.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection and its `missing` list, where a dropped requested ID takes the reason `excluded_source`.
- [ADR 0026](0026-as-of-tiers.md): drift, which a value that upstream no longer has becomes on a rebuild.
- [ADR 0027](0027-derivation-records.md): derivations, the home of the generic filter that we did not choose.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): lock versioning, under which the RCSB PDB keeps no filter for lock version 1.
- [ADR 0030](0030-license-engine.md): the license registry, whose PubChem rules now match a source by its DSN instead of its `SourceName`.
- [ADR 0035](0035-pubchem-fetch-paths.md): the annotation records, which keep their `SourceName` as served.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL query contract, whose declaration for each query gains `source_column` and `sources`, and whose sandbox the filter leaves unchanged.
- [ADR 0057](0057-pubchem-bioactivities.md): the depositor filter on PubChem's assays, which becomes this source filter, keyed on the DSN, with ChEMBL's rows still included by default.
- [ADR 0058](0058-pubchem-selection-in-the-lock.md): the PubChem selection, whose restriction to named sources on each heading entry is this source filter.

## References

1. [PubChem source table, CSV](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV).
   PubChem, NCBI, table as served on 2026-11-29.
   Accessed 2026-11-29.
2. [PubChem Deposition Help](https://webarchive.library.unt.edu/eot2008/20090116125321id_/http://pubchem.ncbi.nlm.nih.gov/deposit/deposit_help.html).
   PubChem, NCBI, archived 2009-01-16 by the University of North Texas Libraries.
   Accessed 2026-11-30.
3. [PubChem Source Information](https://webarchive.library.unt.edu/eot2008/20090131105922id_/http://pubchem.ncbi.nlm.nih.gov/sources).
   PubChem, NCBI, archived 2009-01-31 by the University of North Texas Libraries.
   Accessed 2026-11-30.
4. [PUG REST Documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md).
   PubChem, NCBI.
   Accessed 2026-11-30.
5. PubChem assay descriptions of [AID 1726](https://pubchem.ncbi.nlm.nih.gov/rest/pug/assay/aid/1726/description/JSON) and [AID 720516](https://pubchem.ncbi.nlm.nih.gov/rest/pug/assay/aid/720516/description/JSON).
   PubChem, NCBI, as served on 2026-11-30.
   Accessed 2026-11-30.
6. [PubChem table of assay sources, CSV](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/assay/CSV).
   PubChem, NCBI, table as served on 2026-11-29.
   Accessed 2026-11-29.
7. [chembl_37 Schema Documentation](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/schema_documentation.txt).
   ChEMBL team, EMBL-EBI.
   Accessed 2026-11-30.
8. [Schema Changes Coming in ChEMBL 24](https://chembl.blogspot.com/2018/04/schema-changes-coming-in-chembl24.html).
   ChEMBL blog, April 2018.
   Accessed 2026-11-30.
9. [ChEMBL 35 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_35/chembl_35_release_notes.txt).
   ChEMBL team, EMBL-EBI.
   Accessed 2026-11-30.
10. [ChEMBL 36 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_36/chembl_36_release_notes.txt).
    ChEMBL team, EMBL-EBI, prepared 2025-07-28.
    Accessed 2026-11-30.
11. [`_pdbx_database_status.deposit_site`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_pdbx_database_status.deposit_site.html).
    wwPDB, PDBx/mmCIF dictionary.
    Accessed 2026-11-30.
12. [Category `pdbx_database_status`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Categories/pdbx_database_status.html).
    wwPDB, PDBx/mmCIF dictionary.
    Accessed 2026-11-30.
13. [RCSB Search API metadata schema](https://search.rcsb.org/rcsbsearch/v2/metadata/schema).
    RCSB PDB, as served on 2026-11-30.
    Accessed 2026-11-30.
14. [Usage Policies](https://www.wwpdb.org/about/usage-policies).
    Worldwide Protein Data Bank.
    Accessed 2026-11-30.
15. [Occurrence search API](https://techdocs.gbif.org/openapi/occurrence-search.json).
    GBIF, OpenAPI description.
    Accessed 2026-11-30.
16. [API Downloads](https://techdocs.gbif.org/en/data-use/api-downloads).
    GBIF Technical Documentation.
    Accessed 2026-11-30.
17. [REST API filters](https://www.crossref.org/documentation/retrieve-metadata/rest-api/rest-api-filters/).
    Crossref documentation.
    Accessed 2026-11-30.
18. [Download files from the Hub](https://huggingface.co/docs/huggingface_hub/en/guides/download).
    Hugging Face, `huggingface_hub` documentation, v2.5.0.
    Accessed 2026-11-30.
19. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, 2026-01-29.
    Accessed 2026-11-29.
20. [SQL Language Expressions](https://www.sqlite.org/lang_expr.html), section "The IN and NOT IN operators".
    SQLite documentation.
    Accessed 2026-11-30.
21. [Row and Array Comparisons](https://www.postgresql.org/docs/current/functions-comparisons.html).
    PostgreSQL 19 documentation, section 9.26.
    Accessed 2026-11-30.
22. [Table Expressions](https://www.postgresql.org/docs/current/queries-table-expressions.html).
    PostgreSQL 19 documentation, the `WHERE` clause.
    Accessed 2026-11-30.
