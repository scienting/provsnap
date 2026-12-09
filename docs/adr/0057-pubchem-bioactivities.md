# ADR 0057: PubChem Bioactivities: Per-Assay Records with Pinned Versions, and a Bulk Option

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

PubChem's bioactivity data are in 0.1, through two paths.
By default provsnap reads each selected assay (AID) through PUG-REST at a pinned version and revision, and one record is one deposited row, identified by AID, version, revision, and `PUBCHEM_RESULT_TAG`; compound and target links form record sets of their own.
Because past assay versions come back byte for byte, which our repeat reads showed on one day's evidence, these records may claim the `exact` tier for their deposited fields.
A recipe may instead choose PubChem's bulk bioactivity file, which yields a separate record set of PubChem's summary rows, `dated` at best.
We chose this because assay versions are the only PubChem data we found that upstream serves again at a pinned version, so they are the only PubChem record sets provsnap can rebuild from a lock.
The bulk file covers selections too large for the API.

## Context and Problem Statement

PubChem's bioactivity data are a main reason provsnap exists, and drug-design datasets need them beside the annotations of [ADR 0035](0035-pubchem-fetch-paths.md).
The [PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595) lists 295,360,133 bioactivities in 1,671,325 BioAssays.
The [BioAssay 2017 update](https://academic.oup.com/nar/article/45/D1/D955/2605988) describes screening data from the NIH Molecular Libraries Program and literature data from sources such as BindingDB, IUPHAR, and ChEMBL.

A BioAssay record is a description and a data table.
The description holds the AID with its version and revision, the depositor, the targets, and a typed list of result columns; each data row is one tested substance with an outcome and the depositor's values in those columns.
The full CSV form names each row with a `PUBCHEM_RESULT_TAG`, and its fixed columns include the substance, the compound, and the activity outcome ([BioAssay CSV README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/CSV/README)).
The familiar bioactivity row, with an activity name, a qualifier, a value, and a unit, is not deposited in that shape.
PubChem derives it from the column a depositor flags as the active concentration, and serves it as the `concise` tables and the bulk file ([BioAssay README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/README)).

PUG-REST serves assays one AID at a time, and its [documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md) limits an assay record request to "a single AID with 10000" substances.
Its [tutorial](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest-tutorial) shows paging through larger tables, and offers concise tables per gene and per protein.
The bulk area holds the whole bioactivity table in one file, `Extras/bioactivities.tsv.gz`, whose columns are PubChem's summary of each row ([Extras README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/Extras/README)).

PubChem's assay specification, [`pcassay2.asn`](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/pcassay2.asn), defines `revision` as the "Revision identifier for textual description", and the row-level `version` as the "Version identifier for this AID-SID Result".
So the version changes with the data and the revision with the description text, and a pin names both.

Our probes on 2026-11-29 ran in two rounds; the first stopped after 70 requests when PubChem reported its service status as Red, and the second added 20 requests while it read Green.
They found:

- Assays are versioned, and PUG-REST serves past versions: `?version=1.1` returned the earlier revision of AID 1000, and versions 1.1, 3.1, and 4.1 of AID 66438 were all served, with different substances, outcomes, and columns.
- Past versions are byte-stable: six reads of four past versions, in the ASN.1 text, JSON, and CSV forms, had the same SHA-256 as reads of the same URLs about seven hours earlier, and two matched again three minutes later.
- The `concise` table ignores `?version=` and returns the current rows, so only the full record forms can be pinned.
- A large screen pages through a list key: AID 485290 has 352,260 tested substances, and its full CSV in one request failed with HTTP 400 and the message `Too many SIDs`.
  Its pages of 10,000 rows, about 2.3 MB each, carry `PUBCHEM_RESULT_TAG` numbers that are global to the assay and do not restart on each page, and a page read twice was equal byte for byte.
- One summary request covered 200 assays, so pinning the versions of EGFR's assays takes about 34 requests.
- The compound column is PubChem's current standardization of each substance, not part of the deposit: in version 1.1 of AID 66438, both substances had an empty compound ID.
- Depositor columns differ per assay: AID 1000 has 27 result columns and AID 66438 has 5.
- The concise tables carry no row identifier, and the same pair of assay and substance appears in up to 14 rows of the EGFR protein table.
- Target keys disagree for one target: for EGFR, the gene symbol gave 4,627 assays, the gene ID 4,589, and the protein accession 6,572, and each list holds assays the others miss.
- The EGFR protein concise table returned 53,583 rows from 6,564 assays in one request of 10.9 MB, while the gene table returned 17,352 rows from 252 assays.
- Reading EGFR assay by assay, with batched summaries to pin versions, takes about 6,640 requests, about 28 minutes at 4 requests a second.
  The screen AID 485290 alone takes one list-key request and 36 pages.
- Selecting by depositor or by activity name is far larger: ChEMBL deposits 1,953,598 assays, about 5.7 days at that rate, and 59,930 assays carry a Ki column.
- `bioactivities.tsv.gz` is 3,041,303,411 bytes (about 3.04 GB), was last modified on 2026-11-23, and has no ETag; the area keeps no dated copies ([Extras listing](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/Extras/)).
- Of 144 depositors with live assays in [PubChem's table of its sources](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV), 11 state a license or terms, and those 11 hold 99.5% of the assays.
  The other 133, among them NCATS, the Scripps screening center, EPA ToxCast, the Broad Institute, Sanford-Burnham, and Tox21, state nothing.

Our count on 2026-11-29 of PubChem's assay table, `bioassays.tsv.gz` ([Extras README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/Extras/README)), estimated rows from each assay's number of tested substances, so true row counts may be higher.
It found:

- 1,982,500 assays from 144 depositors, with about 268 million rows.
- ChEMBL deposits 98.5% of the assays but only 4.6% of the rows, while the 726 screens with 100,000 or more tested substances hold 81% of the rows.
- Federal agencies supply part of the rows: NCATS 26.3%, DTP/NCI 3.5%, and EPA ToxCast 1.2%.
- NIH-funded academic screening centers, which are not federal agencies, supply more than half: the Scripps center 19.3%, Sanford-Burnham 13.7%, and the Broad Institute 11.5%, with smaller centers such as NMMLSC (4.7%) and the Johns Hopkins Ion Channel Center (2.6%) adding more.
- 30% of assays name a target by protein accession or gene ID.

ChEMBL's rows reach PubChem by an exchange in both directions.
PubChem imports ChEMBL's assays, and ChEMBL loads a filtered set of PubChem's confirmatory assays: those "deposited as confirmatory assays with at least one 'AC' (Active Concentration) result type" ([ChEMBL, integration of PubChem](https://chembl.github.io/integration-of-filtered-set-of-pubchem)).
ChEMBL's data are under CC BY-SA 3.0 ([ChEMBL FAQ](https://chembl.gitbook.io/chembl-interface-documentation/frequently-asked-questions/general-questions)), and a recipe that also reads ChEMBL directly ([ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md)) can count one measurement twice.

## Decision Drivers

- A lock names bioactivity data that upstream still serves wherever PubChem makes that possible.
- A record holds what the depositor deposited, and PubChem's derivations stay out of its hash.
- Records of one row are identified by upstream identifiers, never by content or position.
- Large selections stay possible, at a cost the user sees, without exceeding PubChem's limits.
- The lock says plainly which record sets are deposits and which are PubChem's summaries, and how far each can be rebuilt.
- License labels rest on statements a person has read, and unknown terms never read as permission.
- Rows that a recipe also reads from ChEMBL directly are visible as duplicates.

## Prior Art and Market

Most users who take bioactivities from PubChem today download its concise tables or bulk files, or script PUG-REST one assay at a time, and record no version.
An [issue in the `sabueso` project](https://github.com/uibcdf/sabueso/issues/98) reports that fetching the assays of EGFR one request per assay stopped after 27 minutes, while a concise table for the target returned its rows in one request.
That is the trade we face: the concise table is fast but is PubChem's derivation with no version, and the per-assay read is slow but names deposits.

ChEMBL's integration of PubChem is the closest curated precedent: it takes a filtered subset of confirmatory assays, and "Updates are carried out every ChEMBL release cycle" ([ChEMBL, integration of PubChem](https://chembl.github.io/integration-of-filtered-set-of-pubchem)).
A ChEMBL release pins those rows; PubChem's own screening rows, with their inactive outcomes, are outside it.
PubChem itself versions assays, and by default "shows and distributes the information from the most recent version" of each ([PubChem's BioAssay database, 2012](https://academic.oup.com/nar/article/40/D1/D400/2903189)).
Its record page gives "version control to the initial submission and all subsequent updates" ([BioAssay 2017 update](https://academic.oup.com/nar/article/45/D1/D955/2605988)).

| Path | Unit of a request | Row identity | Version | What a lock can claim |
| --- | --- | --- | --- | --- |
| PUG-REST per assay | One AID, up to 10,000 rows a request | AID, version, revision, `PUBCHEM_RESULT_TAG` | Pinned and served again, byte for byte in our repeat reads | `exact` for deposited fields |
| PUG-REST concise, per assay, gene, or protein | One assay or target | None; content only | None; `?version=` is ignored | `forward` |
| Bulk `bioactivities.tsv.gz` | One file of about 3.04 GB | PubChem's summary row | None; rewritten in place | `dated` at best |
| ChEMBL release | One release | ChEMBL activity ID | Numbered release | `exact`, for ChEMBL's subset |

The people who care are drug-design and toxicology groups that train on screening outcomes, inactive ones included, and anyone who must later show which assay version a model's labels came from.

## Considered Options

1. Per-assay PUG-REST with pinned versions as the default, one record per deposited row, and the bulk file as an optional path with its own record set (chosen).
2. Concise tables by target or compound.
3. The bulk file as the only path.
4. One record per assay.
5. One record set for both paths, with equal roots.
6. Every depositor that states no license left unverified, federal ones included.

## Decision Outcome

We chose option 1.
Assay versions are the only PubChem data we found that upstream serves again at a pinned version, and our repeat reads found them byte-stable, so pinning them lets a PubChem record set reach `exact`.
`PUBCHEM_RESULT_TAG` is assigned by PubChem within an assay version: it is global to the assay, does not restart on each page, and came back unchanged on a repeat read.
So it is an upstream identifier, not a row position, as [ADR 0020](0020-record-hash-coverage.md) requires.
One record per deposited row keeps the deposit, not PubChem's derivation, in the hash.
The concise tables cannot be pinned, because they ignore the version, which is one more reason to keep summary rows in record sets of their own, below `exact`.
A target as large as EGFR fits under the request ceiling of [ADR 0035](0035-pubchem-fetch-paths.md), and the bulk file serves the selections that do not, such as a whole depositor.
Keeping the bulk rows in their own record set states honestly that they are PubChem's summaries, not deposits, so the lock never claims for them what it claims for pinned assays.
Separate link record sets keep PubChem's current standardization of substances out of the deposited rows, as the annotation links do in [ADR 0035](0035-pubchem-fetch-paths.md).

### Rules

- PubChem's bioactivity data are in the scope of 0.1, through the per-assay path and the bulk path.
- The default path reads each selected assay through PUG-REST and pins its version and revision; the lock records each assay with both ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
- One record is one deposited row, identified by AID, version, revision, and `PUBCHEM_RESULT_TAG`.
- Compound links and target links form separate record sets, as for annotations.
- The record set of deposited rows may claim `exact` for its deposited fields once a repeat read shows that a past assay version comes back byte for byte ([ADR 0026](0026-as-of-tiers.md)).
  Our repeat reads of 2026-11-29 showed this, on one day's evidence, so the record set claims `exact`.
- Summary rows, whether from the bulk file or from a concise table, are never part of the record set of deposited rows.
- Each depositor gets a curated license label in the registry ([ADR 0030](0030-license-engine.md)).
  Federal agencies among the screening depositors that state no license, such as NCATS, DTP/NCI, and EPA ToxCast, are labeled public domain, each label citing the agency's own statement.
  Other depositors that state no license stay unverified until a person reviews them, among them the NIH-funded academic screening centers, such as Scripps, Sanford-Burnham, and the Broad Institute, which are not federal agencies.
- Rows that ChEMBL deposited are included by default, and a recipe may filter by depositor.
- When a recipe also reads ChEMBL directly, a merge flags the rows that the two sources share; the merge runs as a derivation ([ADR 0027](0027-derivation-records.md)).
- A recipe may choose the bulk file, `Bioassay/Extras/bioactivities.tsv.gz`, for a large selection in 0.1.
  Its rows form their own record set of PubChem's summary rows, separate from the per-assay records, and that record set is `dated` at best.
- The lock states which path produced each bioactivity record set and the tier the evidence supports.
- The request ceiling of [ADR 0035](0035-pubchem-fetch-paths.md) applies to the per-assay path, so a plan above it is refused unless the ceiling is raised or the recipe chooses the bulk path.

### Consequences

- Good: a lock of pinned assays names bytes that PubChem still serves, so it can rebuild deposits, which no other PubChem record set can.
- Good: the screening rows that ChEMBL lacks, inactive outcomes included, can be selected with their versions.
- Good: separate link record sets keep a later standardization of a substance from changing a deposited row's hash.
- Good: the depositor filter and the duplicate flag keep a recipe that reads both sources from counting a measurement twice without saying so.
- Bad: the per-assay path is slow for large targets: EGFR takes about 6,640 requests, about 28 minutes, and a depositor such as ChEMBL cannot be read this way at all.
- Bad: a large screen must be read in pages of 10,000 rows through a list key, so the adapter carries paging and a list key whose lifetime PubChem does not state.
- Bad: depositor columns differ per assay, so a row is the assay's typed column list with a value for each column, and turning it into an activity type, value, and unit needs parsers.
- Bad: the bulk path is a download of about 3.04 GB per run, its rows are summaries, and its record set never matches the per-assay records, so the equal-roots rule of [ADR 0035](0035-pubchem-fetch-paths.md) does not join the two paths.
- Bad: ChEMBL's assays are CC BY-SA 3.0, so under the conservative reading of [ADR 0030](0030-license-engine.md) a merged set holding them is share-alike.
- Bad: the academic screening centers, which supply more than half of the rows, stay unverified until their terms are reviewed, so a set holding their rows is never `ok` until then.
- Risk: PubChem states no promise to keep serving past versions, and our evidence of byte stability covers one day and two assays, not a change of PubChem's serializer or a rebuild of its databases.
  The repeat-read check below, and contract tests that replay recorded versions, are how we would notice a change.
- Risk: the compound column of an old version can be empty, because standardization moves; the compound-link record set records the links as served at the time of the lock.

### Confirmation

- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` have no PubChem bioactivity selection yet; both will be revised to match this record.
- A repeat-read check reads the six past-version URLs of our 2026-11-29 probes again on later days, compares their SHA-256 values, and reports any change.
- Contract tests will replay the recorded versions of assays 1000 and 66438, a missing version (HTTP 404), the `Too many SIDs` refusal, and the list-key pages of AID 485290.
- A registry lint fails on a depositor label that lacks its citation or reading date, as for any rule.
- None of these tests exists yet; they arrive with the PubChem adapter, and until then the repeat reads made by hand on 2026-11-29 are the only check.

## Pros and Cons of the Options

### Per-Assay Records with Pinned Versions, and a Bulk Option

The default path reads each assay at a pinned version and stores its deposited rows; the bulk file is an optional path with its own record set.

- Good, because the deposited rows have real identifiers and versions that upstream serves again, byte for byte in our repeat reads.
- Good, because the bulk path serves selections that the API cannot, at a fixed cost.
- Bad, because it needs the largest amount of adapter work: variable columns, paging, per-depositor parsers, and a second path.
- Bad, because the two paths give two record sets that a reader has to tell apart.

### Concise Tables by Target or Compound

A recipe selects a target or compounds, and the adapter reads PubChem's concise tables, one request each.

- Good, because it is the cheapest path by far: EGFR's protein table is one request of 10.9 MB.
- Bad, because the rows are PubChem's derivation with no row identifier, and the table ignores `?version=`, so the record set is `forward` and its records are identified by content.
- Bad, because a value fills few rows of a screen: 12,273 of the 352,260 rows of AID 485290 carry one.
- Bad, because the gene and protein tables disagree, 252 against 6,564 assays for EGFR.

### The Bulk File as the Only Path

The adapter filters `bioactivities.tsv.gz` for every selection.

- Good, because any selection costs the same, and PubChem's limits are never reached.
- Bad, because every run is a download of about 3.04 GB, and the rows are summaries with no version, `dated` at best.

### One Record for Each Assay

Each assay, with all its rows, is one record.

- Good, because the version pin and the record coincide.
- Bad, because one large screen would make a record of tens of megabytes, about 81 MB of CSV for AID 485290 by our page sizes, and a study uses one measurement per compound and target, not one assay.

### One Record Set for Both Paths, with Equal Roots

Both paths would produce one record set, as the compound paths of [ADR 0035](0035-pubchem-fetch-paths.md) do.

- Good, because the choice of path would be invisible in the root.
- Bad, because the bulk rows are PubChem's summaries and the per-assay rows are deposits, so equal roots would force both into the summary shape and drop the deposit.

### Every Unlicensed Depositor Left Unverified

No depositor that states no license gets a label, whatever its status.

- Good, because no label rests on a reading of status rather than a stated license.
- Bad, because most screening rows would never be `ok`, although a federal depositor may publish a statement that a person can read and cite; which ones do is open.

## Open Questions and Further Research

- How does a target selection resolve the gene ID, the gene symbol, and the protein accession, which give different assay lists?
  For EGFR the three lists hold 4,589, 4,627, and 6,572 assays, and each misses assays the others find, so the choice changes what a recipe selects.
  A comparison over a sample of targets, with their organisms, would show whether a union of lists, one named key, or a key with a stated organism serves users best.
  (research priority: high)
- Do past assay versions stay byte-stable across days and across PubChem's releases?
  Our evidence covers reads seven hours apart on one day, for two assays; the scheduled repeat read of the same six URLs costs 6 requests and would make the `exact` claim stronger.
  (research priority: high)
- Under which terms do the academic screening centers publish their data?
  Scripps, Sanford-Burnham, the Broad Institute, and the other NIH-funded centers supply more than half of the rows, state nothing in PubChem, and are not federal agencies, so their rows stay unverified until their terms are reviewed.
  Reading each center's published terms, and the terms of the NIH program that funded the screens, would settle each label.
  (research priority: high)
- Which federal agencies publish a statement that a public-domain label can cite?
  NCATS, DTP/NCI, and EPA ToxCast supply about 31% of the rows between them, and only DTP/NCI states terms in PubChem; reading each agency's own statement would settle its label.
  (research priority: high)
- How does a later failed repeat read affect new locks and existing ones?
  The condition for `exact` was met on 2026-11-29, but no rule says whether a later change of a past version stops new locks from claiming `exact`, and an existing lock's tier is part of its `content` ([ADR 0026](0026-as-of-tiers.md)).
  A rule written once the repeat-read check has run for some weeks would settle it.
  (research priority: medium)
- Should provsnap ever read the bioactivity tables of PubChem's web pages?
  They have no documented interface: PubChem's [widget pages](https://pubchem.ncbi.nlm.nih.gov/docs/widgets) say widgets "are no longer supported", the query service behind the older pages now returns 404 in our probes, and the pages use endpoints that PubChem does not document.
  A documented interface from PubChem would be the precondition.
  (research priority: low)
- How long does a list key live, do its page boundaries stay fixed, and how does `PUBCHEM_RESULT_TAG` relate to the bulk file's `SID Group`?
  A page read twice gave the same tags, but a key that expires mid-run would force a restart (research priority: medium).
- Which form of an assay's values does the record hash: the CSV text, the JSON number, or the exact decimal triple of the ASN.1 text form?
  The forms agreed on the two rows we inspected; a larger comparison would show whether the decimal text always round-trips PubChem's stored value (research priority: medium).
- How do depositor parsers turn deposited columns into an activity type, qualifier, value, and unit, and which depositors get parsers first?
  The census of rows per depositor would rank them (research priority: medium).
- Can past versions of a revoked assay still be fetched, and how do panel assays map to rows of the bulk file?
  Both affect what a rebuild finds (research priority: low).

## Related Decisions

- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, which includes PubChem's bioactivities through both paths.
- [ADR 0017](0017-lock-in-three-parts.md): pinned and observed artifacts, and why the bulk file is observed.
- [ADR 0020](0020-record-hash-coverage.md): the `_id` rules that the row identity must follow.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection, which records each assay with its version and revision.
- [ADR 0026](0026-as-of-tiers.md): the tiers, including the `exact` claim for pinned assay versions.
- [ADR 0027](0027-derivation-records.md): the merge that flags duplicates, and the parsers, as derivations.
- [ADR 0030](0030-license-engine.md): the registry that labels each depositor.
- [ADR 0033](0033-network-politeness.md): the rate limits that set the cost of the per-assay path.
- [ADR 0035](0035-pubchem-fetch-paths.md): the annotation and compound paths, the request ceiling, and the link record sets this record follows.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): ChEMBL read directly, whose rows the duplicate flag compares.

## References

1. [PubChem 2025 Update](https://academic.oup.com/nar/article/53/D1/D1516/7903595).
   Sunghwan Kim et al., Nucleic Acids Research 53(D1):D1516–D1525, 2025.
   Accessed 2026-11-29.
2. [PubChem BioAssay: 2017 Update](https://academic.oup.com/nar/article/45/D1/D955/2605988).
   Yanli Wang et al., Nucleic Acids Research 45(D1), 2017.
   Accessed 2026-11-29.
3. [PubChem's BioAssay Database](https://academic.oup.com/nar/article/40/D1/D400/2903189).
   Yanli Wang et al., Nucleic Acids Research 40(D1), 2012.
   Accessed 2026-11-29.
4. [BioAssay CSV README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/CSV/README).
   NCBI PubChem, undated.
   Accessed 2026-11-29.
5. [BioAssay README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/README).
   NCBI PubChem, modified 2024-03-18.
   Accessed 2026-11-29.
6. [PUG REST Documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md).
   PubChem, NCBI, last updated September 15, 2026.
   Accessed 2026-11-28.
7. [PUG REST Tutorial](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest-tutorial).
   PubChem, NCBI.
   Accessed 2026-11-29.
8. [BioAssay Extras README](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/Extras/README), with the [Extras listing](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/Extras/).
   NCBI PubChem, listing of 2026-11-29.
   Accessed 2026-11-29.
9. [PubChem source table, CSV](https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV).
   PubChem, NCBI, table as served on 2026-11-29.
   Accessed 2026-11-29.
10. [Integration of a Filtered Set of PubChem BioAssay Data](https://chembl.github.io/integration-of-filtered-set-of-pubchem).
    ChEMBL team, EMBL-EBI.
    Accessed 2026-11-29.
11. [General Questions, ChEMBL Interface Documentation](https://chembl.gitbook.io/chembl-interface-documentation/frequently-asked-questions/general-questions).
    ChEMBL team, EMBL-EBI.
    Accessed 2026-11-29.
12. [Issue 98, "Source access for heavily studied targets: measurements, ceilings and batched queries"](https://github.com/uibcdf/sabueso/issues/98).
    `sabueso` issue 98, GitHub, opened 2026-09-30.
    Accessed 2026-11-29.
13. [PubChem Widgets](https://pubchem.ncbi.nlm.nih.gov/docs/widgets).
    PubChem, NCBI.
    Accessed 2026-11-29.
14. [PubChem BioAssay ASN.1 specification, `pcassay2.asn`](https://ftp.ncbi.nlm.nih.gov/pubchem/Bioassay/pcassay2.asn).
    NCBI PubChem.
    Accessed 2026-11-29.
