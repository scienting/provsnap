# ADR 0025: Date Windows and Record Dates

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Every record carries one standard public date, `_public_on`, with its precision, and every date column states its basis and whether it is exact or only a lower bound.
Windows are half-open, a record passes only if its whole date interval fits inside the window, and the lock counts the records left out for an imprecise date or no date.
Each window also carries `closed`, which says whether it can still gain records.
`closed` is stated only for an `as_of` pin on a source whose record date is an accession date, where the answer depends neither on the clock nor on later releases.
We chose these rules so that a temporal claim, such as a training cutoff, never says more than the source's dates support.

## Context and Problem Statement

A lock holds two kinds of time.
A pin, `as_of` or `release`, says which state of a database was read.
A record date says when one record became public at its source, and it stays the same however often the database is read again.
A training cutoff is a statement about record dates, so leakage checks depend on keeping the two apart.

The distinction between these two kinds of time is an old one in databases.
Martin Fowler writes that "actual history records what history should be given perfect transmission of information, while record history captures how our knowledge of history changes" ([Fowler 2021](https://martinfowler.com/articles/bitemporal-history.html)).
SQL:2011 provides "valid time" through application-time periods and "transaction time" through system-versioned tables ([Kulkarni and Michels 2012](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/)).
A pin selects a point in a source's record history.
A record date is a value in the data, and whether it behaves like the source's own record history depends on what the source dates.

Sources date their records in different ways, and a date can say less than it seems to.

- The RCSB Protein Data Bank (RCSB PDB) gives each entry a deposition date and an initial release date ([RCSB attribute details](https://www.rcsb.org/docs/search-and-browse/advanced-search/attribute-details)), and in our probes the initial release date was a midnight-UTC timestamp.
  The two dates can be far apart: under the policy of the Worldwide Protein Data Bank (wwPDB), "HOLD entries are placed on hold for up to one year from the date of deposition" ([wwPDB policy](https://www.wwpdb.org/documentation/policy)).
  The same policy releases new and modified entries "Every Wednesday from 00:00 UTC".
- ChEMBL gives the publication year of a record's source document.
  In the ChEMBL 37 schema, `DOCS.YEAR`, the "Year of journal article publication", is a nullable number ([ChEMBL 37 schema](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/schema_documentation.html)).
- PubChem gives each compound a "Create Date: Date when the Compound record was created".
  It states that its record dates "do not guarantee the precise moments, for example, when data becomes publicly available", with "a lag of a day or more" ([PubChem record dates](https://pubchem.ncbi.nlm.nih.gov/docs/record-dates)).

A window built on these dates and meant to be cited must also say whether it can still gain records.
For a rolling source the answer would depend on the clock, and `content` holds no value taken from the clock ([ADR 0029](0029-determinism-scope.md)).
For a ChEMBL release pin the question is not meaningful, because later releases add records from old papers.

Our first design had four rules for windows, correct for intervals and weak on closure: `closed` was defined for one kind of pin only and was off by one day on the safe side.
That design also accepted a future `as_of` silently, and it did not mark PubChem's dates as lower bounds.

## Decision Drivers

- A temporal claim made from a lock never says more than the source's dates support.
- Two adjacent windows split a dataset with no record in both windows.
- An imprecise or missing date never passes a window by luck, and the records lost that way are visible.
- One standard date column means the same thing across sources, while each source's own dates survive.
- `content` stays free of values from the clock and of the local time zone.
- Closure is stated only where it can be computed from the lock and the source's guarantees.
- The rules can be tested as a table of intervals against windows.

## Prior Art and Market

Half-open intervals are the choice of the SQL standard and of PostgreSQL.
"SQL:2011 has adopted a closed-open period model, i.e., a period represents all times starting from and including the start time, continuing to but excluding the end time" ([Kulkarni and Michels 2012](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/)).
PostgreSQL's built-in `daterange` uses "a canonical form that includes the lower bound and excludes the upper bound; that is, `[)`" ([PostgreSQL docs](https://www.postgresql.org/docs/current/rangetypes.html)).
We use the same convention for `since` and `before`.

SQL:2011 and Datomic also offer as-of reading where the database keeps its history.
The `FOR SYSTEM_TIME AS OF` clause of SQL:2011 "returns all rows whose system-time period start time is less than or equal to the specified timestamp and whose system-time period end time is greater than the specified timestamp" ([Kulkarni and Michels 2012](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/)).
Datomic's `as-of` filter "returns a database 'as of' at a particular point in time, ignoring any transactions after that point", and its `since` filter "includes only datoms added by transactions after that point in time" ([Datomic filters](https://docs.datomic.com/reference/filters.html)).
The `AS OF` clause of SQL:2011 and Datomic's `as-of` both include the stated point, as our `as_of` does.
Datomic's `since` excludes it, where our window's `since` includes it.
SQL:2011 and Datomic run inside a database that keeps every version.
None of the public sources we read answers an as-of query for an arbitrary date.
ChEMBL keeps whole releases ([ChEMBL releases](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/)), the wwPDB archive keeps major versions of files ([wwPDB versioned archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site)), and PubChem's APIs serve only the current state.
We fill that gap from outside: we resolve `as_of` to the release that was current then, records that release, and says when a window can no longer change.

Formats constrain how we read dates.
RFC 3339 allows the `T` and `Z` of a timestamp to be "lower case 't' or 'z'" ([RFC 3339](https://www.rfc-editor.org/rfc/rfc3339)).
TOML 1.0 says that a local date "will represent that entire day without any relation to an offset or timezone" ([TOML 1.0.0](https://toml.io/en/v1.0.0)).
TOML leaves the zone open, so a recipe date needs a rule from us, and we read it as a UTC date.

The table compares the dates that each source or system offers.

| Source or system | Date it offers | Precision | What the date shows | Can a past window gain records? |
| --- | --- | --- | --- | --- |
| RCSB PDB entries | Initial release date; deposition date as a separate column | Day | The day the entry became public | No, once `before` is at most one day after `as_of`: the release date is set when the entry enters the archive |
| ChEMBL documents | Publication year of the source document, nullable | Year, or unknown | A lower bound on when the record could be public at ChEMBL | Not meaningful for a release pin: later releases can add old papers |
| PubChem compounds | Create Date | Day | A lower bound: public access can lag by a day or more | Not computable from `content` for a rolling source |
| SQL:2011 system-versioned tables | System-time period | Timestamp | When the row was current in the database | Answered by the database's own history |
| Datomic | Transaction time | Transaction | When a datom was added | Answered by the database's own history |

The rules in this record are for the people who build temporal splits and post-cutoff test sets.
These people are model developers who must show that a test structure was released after their training cutoff, benchmark organizers, and reviewers who check such claims.
Two properties serve them: two windows on either side of a cutoff never share a record, and a date that is only a lower bound is labeled as one.

## Considered Options

1. Standard record dates with precision, bound type, and basis; half-open windows passed only by whole intervals; counts of excluded records; `closed` only where it is computable; validated `as_of` (chosen).
2. Our first design's four rules, with only the off-by-one fixed.
3. No `closed` in 0.1.

## Decision Outcome

We chose option 1.
It marks lower-bound dates, which option 2 does not, so a temporal claim from a PubChem lock does not overstate what the date shows.
The whole-interval rule keeps adjacent windows disjoint and makes imprecise dates fail safely, and the counts make that loss visible.
Defining `closed` only for an `as_of` pin on an accession date keeps the clock out of `content`, and validating `as_of` against the newest release removes the silent acceptance of a future date.
Option 3 would break an acceptance criterion that depends on `closed`.

### Rules

- Every record carries one standard date, `_public_on`, and its precision, `_public_precision`, which is `day`, `month`, `year`, or `unknown`.
  A date known only to the month or the year is the first day of that period.
  Both columns come from the source's data and are part of the hashed record.
- Each adapter states where `_public_on` comes from, and the source's other dates stay as ordinary columns with roles of their own.
  A null source date, such as a ChEMBL document with no year, gives `unknown` precision.
- Each date column's metadata names its basis, and whether the date is `exact` or a `lower_bound`.
  The schema hash covers this metadata ([ADR 0021](0021-schema-hash.md)).
  The compound dates of PubChem are `lower_bound`.
- Every date is a calendar date in UTC, and a TOML local date in a recipe means that UTC date.
  Where a source timestamp is in RFC 3339 form, its `T` and `Z` may be lowercase.
- A window is half-open: `since` is included and `before` is not.
  It has at least one bound, and when it has both, `since` is earlier than `before`.
- A record's date is an interval of days set by its precision, and the record passes a window only if the whole interval fits inside it.
  A record with `unknown` precision passes no window.
- The lock counts the records that a window leaves out for an imprecise date (`imprecise`) and for no date (`undated`).
- `closed` says whether a window can gain records if the recipe is locked again later.
  It is `true` or `false` only for an `as_of` pin on a source whose record date is its accession date.
  In every other case it is `null`, and reports compute closure from `context`.
  A boolean `closed` is `true` exactly when `before` is on or before the day after `as_of`, because `as_of` is inclusive.
- An `as_of` date must not be later than the source's newest release.
  `content` records the release that it resolves to, beside the date that the recipe states.

### Consequences

- Good: two adjacent windows never share a record, so a temporal split is two windows on either side of a cutoff.
  A record dated only to 2021 fails a window that ends on 2021-10-01, passes one that ends on 2022-01-01, and falls on neither side of a split at 2021-10-01.
- Good: an imprecise date never passes a window by luck.
  The records lost that way are counted in the lock, so the loss is visible.
- Good: recording the bound type keeps a temporal claim from saying more than the date does.
  A PubChem compound can become public a day or more after its recorded date, so passing a window's `before` bound does not show that it was public before that day.
- Good: an `as_of` later than the newest release fails instead of being accepted silently, and any other `as_of` is recorded beside the release it resolved to.
- Neutral: `_public_on` is the day a record became public at its source, not the day the result first appeared anywhere.
  A structure can appear in a preprint before its PDB release, and a ChEMBL activity enters ChEMBL after its paper.
  We state which date we used and leave the choice of cutoff to the analyst.
- Neutral: in 0.1 the PDB adapter can discover entries from a window alone, and for ChEMBL and for PubChem's named compounds a window filters the selection that the recipe names ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
  How a window applies to a PubChem selection by heading, which names no records, is open (see Open Questions and Further Research).
- Bad: a split at a day boundary loses every year-precision and month-precision record that straddles it.
  For ChEMBL, where every dated record has year precision, a split inside a year drops that whole year from both sides.
- Bad: reading a TOML local date as a UTC date can surprise a user in a time zone far from UTC, whose local "2021-10-01" is a different instant.
- Risk: an adapter could declare a date `exact` when the source treats it as approximate, or call a date an accession date when the source can backfill it.
  The declarations are part of the schema hash, so a correction changes the hash visibly.

### Confirmation

- `tests/unit/core/test_dates.py`, `tests/property/test_core_dates.py`, and `tests/unit/core/test_lock_v1_date_vectors.py` are the table-driven and property tests of intervals against windows, including the three year-2021 examples above.
- The known-answer vectors include the `win-*`, `closed-*`, `utc-day-*`, and `claim-*` cases, which the blind verifier in `tests/oracle/` checks independently ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- `tests/unit/core/test_selection.py` checks that `closed` is null unless the pin is `as_of`, and that an `as_of` pin carries the value of the rule or null.
- `tests/unit/core/test_recipe.py` rejects an `as_of` later than the newest release that upstream reports, and checks that `as_of` resolves to the newest release on or before it.
- `tests/unit/core/test_schema.py` covers the basis and bound metadata that the schema hash includes ([ADR 0021](0021-schema-hash.md)).
- Each adapter's contract tests check its date declaration when the adapter lands ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).

## Pros and Cons of the Options

### Standard Dates with Precision and Bound, Whole-Interval Windows, and a Computable `closed`

Every record has `_public_on` and `_public_precision`; date columns declare their basis and bound; windows are half-open and passed only by whole intervals; excluded records are counted; `closed` is a boolean only for an `as_of` pin on an accession date; `as_of` is validated.

- Good, because adjacent windows never share a record.
- Good, because lower-bound dates are labeled, so claims stay within what the date shows.
- Good, because the clock never enters `content`.
- Good, because the loss from imprecise dates is counted.
- Bad, because records with coarse dates are lost at every boundary inside their period.
- Bad, because `closed` is null for most sources, so a reader must compute closure from `context`.

### Our First Design's Four Rules, with Only the One-Day Error Fixed

Keep the four interval rules and correct `closed` to `before ≤ as_of + 1 day`.

- Good, because the interval rules were already correct.
- Good, because it is the smallest change.
- Bad, because `closed` would remain defined for one kind of pin only and would depend on the clock for a rolling source.
- Bad, because a future `as_of` would still be accepted silently.
- Bad, because PubChem dates would not be marked as lower bounds, so a claim would overstate them.

### No `closed` in 0.1

Leave closure out of the lock until a later version.

- Good, because it removes the closure rule from the first release.
- Bad, because an acceptance criterion depends on it: a PDB recipe with a past `as_of` and a closed window must select the same entries on any later day.
- Bad, because adding a member later would need a new lock version ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).

## Open Questions and Further Research

- How long can a PubChem hold delay a compound's first public day beyond its Create Date?
  PubChem documents a Hold-Until date for substances and biological assays, and its page does not say how a held substance affects the Create Date of a new compound.
  We would ask PubChem and test with compounds whose first substance was held, because the answer decides how large the lower-bound gap can be (research priority: high).
- What standard date do PubChem's annotation, link, and bioactivity records carry, and how does a window apply to a PubChem selection by heading?
  An annotation carries no date of its own ([ADR 0035](0035-pubchem-fetch-paths.md)), so under the rules above its records would have `unknown` precision and pass no window, while assays carry deposition and modification dates ([ADR 0057](0057-pubchem-bioactivities.md)).
  A decision record for each PubChem record set's `_public_on` would settle it (research priority: medium).
- Is the RCSB initial release date always the day the entry became public, including for entries released out of the weekly cycle or released again after remediation?
  The declaration `exact` with `accession` rests on that answer.
  A comparison of release dates in the holdings files with the weekly release lists over several years would test it (research priority: medium).
- Should the standard date for ChEMBL be the publication year of the document, or a date that ChEMBL assigns when it adds a record, if ChEMBL can supply one?
  A record-level entry date would make ChEMBL windows far more precise, and would let a later decision define `closed` for them.
  We would review the ChEMBL schema and ask EMBL-EBI (research priority: medium).
- How much data do coarse dates cost in practice?
  We would measure the `imprecise` and `undated` counts for common ChEMBL selections at common cutoffs, so that users know when a year-precision source cannot support a day-precision split (research priority: medium).
- Is reading a TOML local date as UTC the least surprising rule for users far from UTC?
  A short user study, or a review of how analysts state cutoffs in published benchmarks, would tell us whether a recipe should require an explicit zone instead (research priority: low).

## Related Decisions

- [ADR 0015](0015-toml-1-0-with-fixed-limits.md): the TOML 1.0 rules under which a recipe's local date is read.
- [ADR 0020](0020-record-hash-coverage.md): `_public_on` and `_public_precision` are part of the hashed record.
- [ADR 0021](0021-schema-hash.md): the schema hash covers each date column's basis and bound.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): requested IDs that a window excludes are listed as `outside_window`.
- [ADR 0026](0026-as-of-tiers.md): what an `as_of` pin lets a rebuild prove for each record set.
- [ADR 0029](0029-determinism-scope.md): why `content` holds no value taken from the clock.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem annotations, selected by heading and carrying no date.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem assays, which carry deposition and modification dates.

## References

1. [Bitemporal History](https://martinfowler.com/articles/bitemporal-history.html).
   Martin Fowler, 7 April 2021.
   Accessed 2026-11-28.
2. [Temporal Features in SQL:2011](https://sigmodrecord.org/2012/09/30/temporal-features-in-sql2011/).
   Krishna Kulkarni and Jan-Eike Michels, SIGMOD Record 41(3), September 2012, doi:10.1145/2380776.2380786.
   Accessed 2026-11-28.
3. [Attribute Details](https://www.rcsb.org/docs/search-and-browse/advanced-search/attribute-details).
   RCSB Protein Data Bank, Advanced Search documentation.
   Accessed 2026-11-28.
4. [wwPDB Deposition Policies and wwPDB Biocuration Procedures](https://www.wwpdb.org/documentation/policy).
   Worldwide Protein Data Bank, Section A, version 5.6, October 2026.
   Accessed 2026-11-28.
5. [chembl_37 Schema Documentation](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/schema_documentation.html).
   EMBL-EBI, ChEMBL release 37.
   Accessed 2026-11-28.
6. [Record Dates](https://pubchem.ncbi.nlm.nih.gov/docs/record-dates).
   NCBI, PubChem documentation, last modified 2026-11-25.
   Accessed 2026-11-28.
7. [Range Types](https://www.postgresql.org/docs/current/rangetypes.html).
   The PostgreSQL Global Development Group, PostgreSQL 19 documentation.
   Accessed 2026-11-28.
8. [Database Filters](https://docs.datomic.com/reference/filters.html).
   Datomic documentation.
   Accessed 2026-11-28.
9. [RFC 3339: Date and Time on the Internet: Timestamps](https://www.rfc-editor.org/rfc/rfc3339).
   G.
   Klyne and C.
   Newman, IETF, July 2002.
   Accessed 2026-11-28.
10. [TOML v1.0.0](https://toml.io/en/v1.0.0).
    Tom Preston-Werner, Pradyun Gedam, et al., version 1.0.0.
    Accessed 2026-11-28.
