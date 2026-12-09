# ADR 0035: PubChem Fetch Paths

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

The main use is a selection by heading: a recipe names PubChem annotation headings, optionally restricted to named sources or to license labels.
Provsnap reads every page of each, and of its "(Complete)" variant, through PUG-View's per-heading endpoint.
A recipe may also name a few compounds, an option that is not the dominant use, whose annotations come from whichever costs fewer requests: each compound's PUG-View record, or the named headings' pages filtered to those compounds.
One record is one annotation, identified by its `ANID`, heading, and heading type, holding its raw text exactly as served and no compound list, so it is identical whichever path produced it; its compound links form a separate record set.
`compounds` come from PUG-REST, PubChem's Power User Gateway REST interface, for the linked compounds by default and for named ones, in POST batches of up to 1,000 IDs with `Complexity` read exactly.
A ceiling of 10,000 requests per host per run applies, an optional bulk path for `compounds` must give the same root, and PubChem's bioactivities follow [ADR 0057](0057-pubchem-bioactivities.md).
We chose this because drug-design datasets ask for a kind of annotation across PubChem, which the per-heading endpoint serves in tens of requests, and because the fetch path must never change a record hash.

## Context and Problem Statement

PubChem has no releases.
NCBI's [compound README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README) calls its full dump "a 'running' full dump that is updated daily", one that "always contains a snapshot of the entire database in its most recent state".
It also says "Only those files containing records that have changed will be updated on any given day".
That database is large: the [PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595) reports 119 million compounds, 322 million substances, and 295 million records of biological activity from more than 1,000 sources.

PubChem offers three ways in.
PUG-REST, according to its [documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md), returns property tables for one or more compounds, and lets "a list of CID integers" move "to the POST body".
[PUG-View](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-view.md) is designed mainly to provide "complete summary reports on individual PubChem records", and "cannot take multiple CIDs in a single request, whereas PUG-REST can".
PUG-View also has a per-heading endpoint, `annotations/heading`, that "can provide information of a specific type across all of PubChem's primary databases".
Its pages carry `Page` and `TotalPages` values, because "some headings have more data than others, and retrieval is limited".
Because "a heading may refer to different types of PubChem records", a request names the heading type, such as `Compound`, and PUG-REST lists "all annotation headings (and their types) for which PubChem has any data".
The [FTP site](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/downloads.md) "allows the user to download various kinds of PubChem data in bulk", where "now HTTP access is preferred", and its Compound area holds dumps "without annotations and 3-D conformer models".

PubChem asks for restraint.
Its usage policy asks that "any user, application, or organization not make more than 5 requests per second" ([programmatic access](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/programmatic-access.md)), and the [2018 PUG-REST paper](https://academic.oup.com/nar/article/46/W1/W563/4990016) adds "No more than 400 requests per minute".
The PUG-REST and PUG-View pages tell anyone with a large dataset that "there are likely more efficient ways to approach bulk access", and link the bulk download page.
The [throttling page](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/dynamic-request-throttling.md) says a client that "continuously exceeds the limit" is blocked, and that "the blocking time only grows".

Our first design selected annotations per compound: a recipe listed compound IDs and headings, and a planner chose between the per-heading endpoint and one request per compound by request count.
That design assumed that users want a few molecules' annotations.
The work provsnap mainly serves, building datasets for drug design, asks a different question: every measured value of one kind, such as every solubility value, across PubChem.
Some users still want every property and annotation of a few chosen compounds, so that use stays, as the smaller one.
Our probes on 2026-11-27 found:

- PUG-View's per-compound view returns one record per request, and the record for aspirin alone is 1,837,193 bytes uncompressed.
  At 5 requests a second, 100,000 records take at least 5.6 hours.
- The per-heading endpoint returns pages of annotations across compounds, and its items matched the per-compound view for the three compounds we checked (2244, 24763, and 100000).
- An annotation's `ReferenceNumber` is an ordinal within one per-compound response, not an identifier.
- PUG-REST answers a request for `CanonicalSMILES` and `IsomericSMILES` with keys named `ConnectivitySMILES` and `SMILES`.
- A nonexistent compound ID in a batch comes back as a bare object with HTTP 200, and an invalid one fails the whole batch with 400.
- PUG-REST has no modification date for compounds.
  Its [documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md) lists `creation`, "when a CID first appeared", as the only date for compounds, and gives modification dates for substances and assays.
- PUG-REST's JSON output truncates `Complexity` to an integer, which loses the fraction for about 15.5% of records (3,874 of the 24,963 records we sampled from the SDF dump).
  The CSV output and the SDF files carry the exact value, for example 22.9 where JSON gives 22.
- A batch of 1,000 compound IDs returned its properties in about 0.9 seconds, measured on compound IDs 1 to 1,000 only.
- NCBI rewrites the full compound dump, `CURRENT-Full`, in place under the same URLs with no ETag, and its dated copies expire.
  Its SDF form is 359 chunks totaling about 109 GiB, and a selection of 1,000 realistic compounds touched about 85 chunks, about 25 GiB.

Our probes on 2026-11-29 measured the per-heading endpoint itself:

- PubChem's [heading list](https://pubchem.ncbi.nlm.nih.gov/rest/pug/annotations/headings/JSON) holds 733 pairs of heading and heading type, 552 of them of type Compound, and 89 of those are "(Complete)" variants such as `Solubility (Complete)`.
- Every full page holds 1,000 annotations, and a page takes 2 to 3 seconds: first pages averaged 3.07 seconds and later pages 2.32 seconds, one request at a time.
- `Melting Point` is 20 pages, `LogP` 43, and `Solubility` 74, while `GHS Classification`, one of the larger headings, is 359.
- Within one capture, `TotalPages` never changed between page 1 and later pages, and `ANID` values were strictly ascending with no overlap between pages.
- Each of 222,531 distinct `ANID` values mapped to exactly one source record, a pair of `SourceName` and `SourceID`, and one `ANID` appears under several headings.
  `ANID` values and their order were unchanged across two days, while the linked compounds changed on 4 of 8,490 annotations.
- Every annotation object carried `SourceName`, `SourceID`, `ANID`, and `Data`, and 95.7% carried `LinkedRecords`, the records the annotation links, by type, with compounds under `CID`.
- A compound's own PUG-View record shows an annotation under that compound only: its references carry `ANID` and `ReferenceNumber` and no `LinkedRecords`.
- About 8% of annotations, an estimated 4.7 million, carry `ExternalTableName` pointers to tables that PUG-View does not return.
  `Chemical-Target Interactions` and `Drug-Drug Interactions` are headings of such pointers.
- The pages of two headings, `Optical Rotation` and `HPLC`, are labeled UTF-8 but contain raw Latin-1 bytes for the plus-minus, degree, and micro signs.

Our census of candidate drug-design headings, also on 2026-11-29, read every page of 32 plain headings and of the 13 "(Complete)" variants among them, in 331 requests over 18 minutes.
It found:

- The plain headings hold 272,350 annotations from 34 sources, linking 131,652 compounds, and the largest are `Solubility` (74 pages), `LogP` (43), `Melting Point` (20), `Dissociation Constants` (14), and `ATC Code` (14).
- Each "(Complete)" variant holds the full items of the Hazardous Substances Data Bank (HSDB) for a compound.
  The plain heading holds the same HSDB `ANID` cut to its first items, four in almost every case, plus a last item that PubChem wrote, pointing to the variant.
  On the shared records the variants hold 1.0 to 3.3 times as many items, and the count in PubChem's last item disagrees with the variant in up to 4% of cut records (25% in `Solubility`).
- 30,179 annotations of the plain headings (11.1%) hold only an `ExternalTableName` pointer.
  `NIOSH Toxicity Data`, `Other Toxicity Values`, `Drug Targets`, and `Antiviral Activity` are pointers entirely, as are 83.7% of `Dissociation Constants`, 56.7% of `Drug Indication`, and 36.1% of `Drug Warnings`.
- One `ANID` appears under up to 30 of the 45 headings, never under two sources.
- Five pages of `ATC Code` carry Windows-1252 bytes in the strings of one source, WHO ATCvet, which a strict UTF-8 decoder rejects.

Biological activities need care.
PubChem's bioactivity data are in the scope of 0.1, and they are a main reason provsnap exists ([ADR 0004](0004-scope-of-0-1.md)).
PubChem serves its measured activities as BioAssay data, counted in the [PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595) as records of biological activity, and in our probes a compound's PUG-View record held them only as a pointer to an external `bioactivity` table.
So the annotation paths of this record do not read them; [ADR 0057](0057-pubchem-bioactivities.md) decides how provsnap does.

The public listings agree that the dump is rewritten in place and that its dated copies expire.
The [SDF listing](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/) names each chunk by a range of 500,000 compound IDs, shows chunks last modified on different days, and places a `.md5` file beside each one; its README says "MD5 checksum files are also present".
The [Weekly and Monthly listings](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/) held only five and four dated directories on 2026-11-28.
Creation dates come from a separate file: the [Extras README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/Extras/README-Extras) describes `CID-Date.gz` as "a listing of all (live) CIDs with their creation date", and says each Extras file "is regenerated in full with every full or incremental dump".
No compound file carries a date of its own, so a bulk record set needs the SDF chunks and `CID-Date.gz` together.

## Decision Drivers

- A recipe asks for the data a study needs, a kind of annotation across PubChem, without first listing compounds, and can still name a few compounds.
- Provsnap's defaults stay within PubChem's usage policy, and the polite path is the one a recipe gets without asking.
- The fetch path never changes a record hash: an annotation record is the same from a heading's pages or a compound's record, and the same compounds give the same root through the API or the bulk files.
- Every hashed value is the value PubChem served or computed, not a rendering that provsnap transformed or truncated.
- An upstream change during a run is detected, never silently mixed into one lock.
- A change in PubChem's response shape fails loudly, as a typed error.
- The lock states honestly how reproducible a PubChem record set is.
- Large selections stay possible, at a cost in disk and time that the user sees before the run.

## Prior Art and Market

The table compares the routes as PubChem documents them and as our probes measured them.

| Path | Unit of a request | Batching | Dates | Versioning | Use in provsnap |
| --- | --- | --- | --- | --- | --- |
| PUG-REST property tables | A list of compound IDs | POST body; CSV, JSON, XML, and other formats | `dates` operation, creation only for compounds | Current state only | `compounds`, for the IDs that annotations link (by default) and for named compounds |
| PUG-View per record | One compound | None; "cannot take multiple CIDs" | None in the annotation | Current state only | Annotations of named compounds, the smaller use |
| PUG-View per heading | One heading and heading type, one page | 1,000 annotations a page, across all compounds | None | Current state only | Annotations of each selected heading, every page, the main use |
| FTP `CURRENT-Full` dump | One chunk of 500,000 compound IDs | Whole chunks; a selection costs every chunk it touches | `CID-Date.gz`, creation only | Rewritten in place; incremental dumps kept for weeks or months | The optional bulk path for `compounds` |

PUG-REST and PUG-View share PubChem's service limits, and the 30-second limit on each request bounds the batch size, as PubChem's [programmatic access page](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/programmatic-access.md) says: "PubChem has a standard time limit of 30 seconds per web service request".
NCBI's policies govern the FTP host, and we have not yet written our host policy for it.

[PubChemPy](https://pypi.org/project/PubChemPy/), "A simple Python wrapper around the PubChem PUG REST API", is a Python client for PUG-REST; its latest release is 1.0.5 of September 8, 2025.
Its [Python module](https://raw.githubusercontent.com/mcs07/PubChemPy/main/pubchempy.py) maps a 503 to `ServerBusyError` and leaves the retry to the caller, and its [advanced guide](https://raw.githubusercontent.com/mcs07/PubChemPy/main/docs/guide/advanced.md) advises requesting full records "individually or in small groups".
It does not wrap PUG-View, and an open [issue on PUG-View support](https://github.com/mcs07/PubChemPy/issues/119) collects requests for annotations such as solubility and mechanism of action.
The R package [`webchem`](https://raw.githubusercontent.com/ropensci/webchem/master/R/pubchem.R) (version 2.0.0) sleeps 0.2 seconds before each request and sends one property request per compound ID, which stays at 5 requests a second and still makes 1,000 requests where one POST would do.
Its [`pc_sect` function](https://docs.ropensci.org/webchem/reference/pc_sect.html) reads PUG-View one compound and one section at a time.
Neither library uses the per-heading endpoint or the bulk files, and neither records hashes, dates, sources, or the state of the data it read.

[PubChemLite for Exposomics](https://zenodo.org/records/22953038) comes closest to a versioned annotation dataset: monthly CSV files under CC BY 4.0 on Zenodo, which hold counts of annotations per category for each compound, not the annotations themselves.

Researchers who build datasets from PubChem today, in our experience, script PUG-REST through one of these clients, scrape PUG-View one compound at a time, or download SDF chunks by hand.
None of these routes records which state of PubChem a dataset came from, or the source and license of each annotation.
Provsnap differs in three respects.
First, it reads annotations by heading, so a recipe asks for all solubility annotations in 79 requests, 74 pages and the 5 of its "(Complete)" variant, instead of one request per compound.
Second, it plans the annotation requests before sending them, so it refuses a plan above provsnap's request ceiling after only the page-1 reads it needs to count them.
Third, it makes the record hashes independent of the path, so a lock built from bulk files and a lock built from the API can be compared.
We expect the people who care to be drug-design and cheminformatics groups that train on PubChem annotations and properties, and anyone who must later show which annotations and values a model saw.

## Considered Options

1. Annotations selected mainly by heading and read in full per heading, named compounds as a smaller option, one record per annotation whatever the path, and links in their own record set; compounds from PUG-REST, with a bulk option (chosen).
2. Annotations selected only per compound and read through the per-compound view.
3. A planner for every selection that chooses per heading or per compound by request count, as our first design did.
4. One record per compound and heading, with the annotations merged during the fetch.
5. Bulk files only in 0.3, as first planned.
6. Treating bulk files as pinned artifacts.
7. `Complexity` from PUG-REST's JSON output.
8. Compound links as a column outside the hash.

## Decision Outcome

We chose option 1.
Selecting by heading matches what a drug-design study asks for, and the per-heading endpoint is the cheapest way to read it.
Our census read all 32 candidate headings and their 13 variants in 331 requests, about 18 minutes, far below the ceiling.
Reading the "(Complete)" variants keeps HSDB's full items, which the plain headings cut short, and recording pointer records keeps visible the part of a heading whose data PUG-View does not serve.
Named compounds stay as the smaller use, for a user who wants every property and annotation of a few compounds.
For them the planner of our first design stays, and takes whichever path costs fewer requests; because an annotation record is identical from either path, its choice never changes a hash.
The selection by heading always reads whole headings, so the planner has nothing to choose there.
One record per annotation keeps each record tied to one source record, by its `ANID`, so its license and its raw text stay those of one source.
The same annotation must give the same record from either path, and the compound links are where the two paths differ, so the links form a record set of their own, hashed like any other.
PUG-REST in batches of up to 1,000 compound IDs is the cheapest path for `compounds` in bytes at every size, and in requests below about 360,000 compounds: 100,000 compounds take about 200 requests, for properties and creation dates.
The bulk path gives users with very large compound sets a way to make fewer PUG-REST calls.
Its roots must match the API path, so the choice of path stays invisible in the `compounds` record-set root, and `diff` reports the two record sets as equal while the two locks' snapshot IDs still differ.
Reading `Complexity` exactly, fixing each hashed column's type by schema, and keeping one-path fields such as the `XLogP` variant out of the hash are what make that equality possible.

### Rules

- The main way to select PubChem `annotations` is by heading: the leaf `TOCHeading` of heading type Compound.
  The selection may be restricted to named sources, by `SourceName`, or to license labels from the license registry ([ADR 0030](0030-license-engine.md)).
- `annotations` requires a `headings` list in the recipe, and fetching a named compound's whole record needs an explicit flag.
- Provsnap reads every page of each selected heading from the per-heading endpoint, `annotations/heading/JSON?heading=…&heading_type=Compound&page=N`.
  A source or label restriction filters the annotations read; it does not change the pages read.
- When a plain heading is selected, provsnap also reads its "(Complete)" variant where one exists, and stores the annotations of both as raw records.
- A recipe may also select named compounds, which is not the dominant use.
  Provsnap reads their structures and computed properties from PUG-REST.
  For their annotations, the planner uses whichever costs fewer requests for each selection: each named compound's own PUG-View record, or the pages of the named headings filtered to those compounds.
- The selection by heading and source always reads whole headings.
  Documentation and examples present the selection by heading first.
- One record is one annotation, identified by its `ANID`, heading, and heading type; it holds its raw text exactly as served, and no compound list.
- An annotation record is identical whichever path produced it, the pages of a heading or a compound's record.
  One normalization step serves both annotation endpoints.
  `ReferenceNumber`, `IsToxnet`, and the heading path are columns outside the hash ([ADR 0020](0020-record-hash-coverage.md)).
- The compound links of an annotation, each a compound ID with the `ANID`, heading, and heading type, form a separate record set.
  The per-heading pages give every link of an annotation, and a compound's record gives the links to that compound.
- An annotation that holds only an `ExternalTableName` pointer is recorded as a pointer record; reading the external tables is decided later.
- A page that is not valid UTF-8 keeps its raw bytes.
  Its invalid bytes are decoded by a fixed Windows-1252 rule, each record whose text held a byte the rule decoded is flagged as repaired, and known-answer vectors cover the rule ([ADR 0019](0019-unicode-without-normalization.md)).
- Values parsed from annotation text come from parsers written per source and heading, which run as derivations and leave the raw text in the record set ([ADR 0027](0027-derivation-records.md)).
- The merge of annotations by compound is a derivation too; where a plain heading and its "(Complete)" variant were both read, it prefers the complete HSDB items.
- The pager checks each page against a strict schema, and asserts that `TotalPages` stays constant and that `ANID` values are unique and strictly ascending.
  At the end it reads the first and last pages again, and fails the run if either changed.
- A selection by heading also fetches the `compounds` records of the compounds its annotations link; this is on by default, and a recipe can turn it off.
- `compounds` comes from PUG-REST, for those linked IDs and for any named compounds, in POST batches tuned up to 1,000 per batch.
- `Complexity` is recorded and hashed as its exact value, a `float64`, read from PUG-REST's CSV output or another response that carries the exact value.
- Provsnap's compound schema has no modification date, because PUG-REST gives none for compounds.
- The planner reads page 1 of each selected heading, and of each variant, to learn `TotalPages` before it reads the rest.
- By default the planner refuses a plan above 10,000 requests per host per run, and a refusal for `compounds` names the bulk files instead.
  A flag raises the ceiling.
- Every response is checked against a strict schema, and an unknown or missing key is a typed error, never a null.
- Compound IDs that PubChem does not return, named or linked, are listed as missing; the reason code for a linked compound is open ([ADR 0024](0024-selection-recorded-in-the-lock.md)).
  The adapter checks batches locally first, so one invalid ID cannot fail a batch.
- An optional bulk path serves `compounds`, chosen through a PubChem `fetch` option in the recipe: `api`, `bulk`, or `auto`.
  The default and the `auto` policy are open, and a later record sets them.
- The bulk path reads only the `Compound/CURRENT-Full/SDF` chunks that the compound IDs touch, joined with `Compound/Extras/CID-Date.gz` for creation dates.
- Bulk files are observed artifacts, not pinned ones, and a record set read from them is `dated` at best ([ADR 0026](0026-as-of-tiers.md)).
- A bulk run records the dump's `TIMESTAMP`, and fails if any chunk's `Last-Modified` changed during the run.
- Every bulk file is checked against the `.md5` file that NCBI publishes beside it, and hashed with SHA-256.
- A bulk download resumes with `If-Range` and the `Last-Modified` date, because the host sends no ETag, and it handles a 200 answer by restarting.
- The disk preflight of [ADR 0037](0037-store-and-catalog-consistency.md) applies, and a bulk run needs 25 to 110 gibibytes.
- Bulk and API locks of the same compounds give identical `compounds` record-set roots.
  A field that only one path supplies, such as the per-record variant of `XLogP`, is stored only as a column outside the hash.
- PubChem's bioactivity data are in the scope of 0.1, read as [ADR 0057](0057-pubchem-bioactivities.md) decides.

### Consequences

- Good: a recipe asks for the data a study needs: all solubility annotations take 79 requests, with its "(Complete)" variant, and `Melting Point`, `LogP`, and `Solubility` together take 142.
- Good: a user who wants a few compounds can still name them and pays for the cheaper path: one annotation request per compound, or per compound and heading, or the pages of the named headings.
- Good: HSDB's full items survive in the "(Complete)" records, and the merge can prefer them without losing the plain heading's records.
- Good: each annotation record belongs to one source record, so the license engine labels it from one source's fields, and a parser for one source and heading meets one source's text.
- Good: each hashed column takes the type its schema declares, whatever the path ([ADR 0018](0018-canonical-json-and-number-domain.md)), so the path does not change a record hash.
  A column declared as a string is hashed exactly as received, so mass strings such as `"314.4"` keep their trailing zeros, and a numeric column is hashed by value, so the SDF text `1.2` and the JSON number `1.2` hash alike.
  Cross-path contract tests enforce equal records and roots.
- Good: a response whose keys PubChem has renamed fails the run with a typed error instead of producing nulls in the lock.
- Bad: the adapter carries two annotation endpoints, and a user who wants an annotation's compounds joins a second record set.
- Bad: a large heading such as `GHS Classification` costs 359 requests, and a source restriction saves none, because the [PUG-View documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-view.md) names no source parameter for the endpoint.
- Bad: reading the variants adds requests, 42 pages for the 13 variants of the census headings, and a plain HSDB record and its variant overlap in content.
- Bad: for a selection by heading, the linked compounds are known only after the annotations are read, so the request count for `compounds` is known later than the one for annotations.
  The planning step of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) has no place for that count yet.
- Bad: the `property` role's method for `XLogP` reads `XLogP3 or XLogP3-AA, variant not stated by PUG-REST`.
  The [SD field documentation](https://ftp.ncbi.nlm.nih.gov/pubchem/specifications/pubchem_sdtags.txt) names two fields, `PUBCHEM_XLOGP3` and `PUBCHEM_XLOGP3_AA`, while the PUG-REST [property table](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md) has only `XLogP`.
- Bad: the bulk path costs 25 to 110 gibibytes of disk and transfer for a realistic set of 1,000 or more compounds, because a selection costs every chunk it touches, and it never reaches the `exact` tier.
- Bad: every live bulk run is a heavy download that we approve one run at a time, so we test the bulk path mostly offline.
- Risk: the per-heading endpoint is paged over data that changes daily, and a change between pages could skip or repeat annotations.
  The constant `TotalPages`, the ascending `ANID` values, and the reread of the first and last pages are how we would notice.
- Risk: about 8% of all annotations, and 11.1% in the census headings, are pointer records with no data, so a heading such as `Drug Targets` gives a user pointers only until the external tables are read.
- Risk: the Windows-1252 repair could misread bytes written in another encoding.
  For the plus-minus, degree, and micro signs seen so far, Windows-1252 and Latin-1 agree, and the repaired flag lets a reader find every record the rule touched.
- Risk: NCBI changes the chunk layout.
  The [README for the SDF chunks](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/README-Compound-SDF) records that "in Nov 2019, the number of records per file was increased from 25,000 to 500,000", so the planner should read chunk ranges from the listing rather than assume a size.
- Risk: the Extras listing contradicts its README.
  The README says every Extras file is regenerated with every dump, and the [Extras listing](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/Extras/) showed `CID-PMID.gz` last changed on 2025-08-29.
  `CID-Date.gz` was rewritten on the day we looked; a bulk run that finds `CID-Date.gz` older than the chunks it reads would be a sign that the join mixes states.
- Before the PubChem adapter is built, we write a host policy for `ftp.ncbi.nlm.nih.gov` that cites a statement from NCBI.
  The default policy applies until then: 4 connections and 5 requests a second.
- How `robots.txt` applies to the bulk host is open.

### Confirmation

- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` still select annotations per compound, with compound IDs together with `headings`.
  Both will be revised to match this record, with the selection by heading as the main form, and until then they disagree with it.
- A cross-path contract test requires the recorded responses for compounds 2244, 24763, and 100000 to give identical annotation records from the per-heading pages and from each compound's record.
  The same test requires every compound link that a compound's record gives to appear among the links of the per-heading pages.
- Known-answer vectors cover the Windows-1252 repair, and a contract test replays a recorded `ATC Code` page and expects records flagged as repaired.
- A contract test replays a recorded plain heading and its "(Complete)" variant, and expects both sets of raw records.
- Pager tests replay recorded per-heading pages and expect a typed error when `TotalPages` changes, when `ANID` values repeat or fall out of order, and when the first or last page changes on the reread.
- Contract tests replay the renamed keys, the bare object for a missing ID, and the 400 for an invalid ID, and a planner test expects a refusal above the ceiling.
- A cross-path contract test requires bulk and API locks of the same compounds to give equal `compounds` roots.
- Bulk-path tests use synthetic SDF chunks served by the fault server.
- None of these tests exists yet; they arrive with the PubChem adapter.

## Pros and Cons of the Options

### Annotations by Heading, with Named Compounds as an Option

A recipe names headings, provsnap reads every page of each, and one record holds one annotation whatever the path.
A recipe may also name compounds, whose annotations come from the cheaper of their own records and the filtered heading pages, and compounds come from PUG-REST, with an optional bulk path.

- Good, because the main selection asks for a kind of annotation across PubChem, which is what a drug-design dataset needs.
- Good, because a user who wants a few compounds can still name them.
- Good, because the request count of every heading selection is known after one page-1 read per heading, and plans above the ceiling are refused.
- Good, because the drug-design headings we measured take 1 to 74 pages each, so a run stays far below the ceiling.
- Good, because the bulk path exists for users whose compound sets are so large that PUG-REST calls would be the bottleneck, without changing their roots.
- Bad, because the adapter carries two annotation endpoints, a pager with its own consistency checks, and an SDF parser.
- Bad, because an annotation's compounds sit in a second record set, which a reader joins.

### Only Per-Compound Annotations

A recipe lists compound IDs and headings, and every annotation comes from `data/compound/<CID>/JSON?heading=…`, one compound per request.

- Good, because it is the simplest client, and each response belongs to exactly one compound.
- Bad, because it takes one request per compound, so a large selection exceeds the request ceiling: 100,000 compounds with three headings would need about 300,000 requests, about 21 hours at the 4 requests a second that [ADR 0033](0033-network-politeness.md) sets for PubChem.
- Bad, because a recipe has to know first which compounds to ask about, which is the question a drug-design study usually wants answered.
- Bad, because it is the pattern PubChem's usage policy steers large users away from.

### A Planner for Every Selection

Every selection names compounds and headings, and the planner picks, by request count, between the two endpoints, with one normalization step serving both.

- Good, because a small selection of compounds pays only for its own compounds; we keep this planner for named compounds.
- Bad, because the main selection asks for every annotation under a heading, which only the whole heading gives, so a planner has nothing to choose there.
- Bad, because it keeps a selection of compounds at the center of the recipe, which few uses need.

### One Merged Record for Each Compound and Heading

The adapter would merge every annotation that links a compound under one heading into one record for that compound.

- Good, because a reader gets one row per compound without a further step.
- Bad, because one record would mix sources under different licenses, so the license engine could not label it from one source.
- Bad, because one annotation that links several compounds would be copied into several records.
- Bad, because the merge is a choice about the data, and a choice made during the fetch is hidden from the lock; as a derivation it is recorded and hashed ([ADR 0027](0027-derivation-records.md)).

### Bulk Files Only in 0.3, as First Planned

The 0.1 adapter would use only the APIs, and bulk files would wait for the mirroring work of 0.3.

- Good, because 0.1 would be smaller, and the API path is cheaper in bytes at every selection size PubChem can hold.
- Bad, because a user with a very large compound set would have no path that avoids many PUG-REST calls.
- Bad, because adding bulk later without the hash rules above could give the same compounds different roots on the two paths.
- We chose an optional bulk path for compounds in 0.1, as a way to make fewer PUG-REST calls.

### Treating Bulk Files as Pinned Artifacts

The lock would pin each SDF chunk's SHA-256, and `sync` would expect the same bytes.

- Good, because the lock would name the exact bytes the records came from.
- Bad, because the dump is rewritten in place and its dated copies expire, so upstream does not keep those bytes.
  A pinned chunk can become impossible to fetch on any day its records change, and 268 of the 359 chunks had changed in November 2026 when we looked on 2026-11-28.
- Bad, because the [compound README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README) describes only a current dump and short-lived incremental dumps, with no archive of past states.

### Reading `Complexity` from PUG-REST's JSON Output

The adapter would read `Complexity` from the same JSON response as the other properties.

- Good, because one response format would serve every property.
- Bad, because it truncates the value: 22.9 becomes 22, for about 15.5% of records in our sample.
- Bad, because the bulk path reads the exact value from SDF, so the two paths would give different hashes for the same compound.

### Compound Links as a Column Outside the Hash

Each annotation record would carry its links in a column marked `hashed: false`, as [ADR 0020](0020-record-hash-coverage.md) allows for a column that only one path supplies.

- Good, because the record would hold its links, with no join.
- Bad, because no hash would cover the links, so a changed link, which our probes saw on 4 of 8,490 annotations in one day, would go unnoticed.
- Bad, because the per-compound path would still fill the column with one compound only, so the column would differ by path.

## Open Questions and Further Research

- How does the adapter plan the `compounds` requests of a selection by heading, which depend on the annotations it has read?
  The ceiling must still refuse a plan before most requests are sent, and the protocol of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) has one planning step.
  A second planning step after the annotations, or an upper bound from the census counts of linked compounds, are candidates (research priority: high).
- How and when does provsnap read the external tables behind pointer records?
  In the census headings they hold 11.1% of annotations, including most of `Dissociation Constants` and over half of `Drug Indication`, and their service is not described in the PUG-View documentation we read (research priority: high).
- Which headings make up the drug-design set of 0.1?
  Our census measured 32 candidates, with their sources, licenses, and value formats; toxicity, `Solubility`, `LogP`, `Dissociation Constants`, and `Caco2 Permeability` are our priorities, and the final list is not yet fixed (research priority: medium).
- How does a recipe write named compounds beside headings?
  The recipe model's revision would settle it (research priority: medium).
- Is the repaired flag a hashed column?
  The flag marks records whose text held a decoded byte, and [ADR 0020](0020-record-hash-coverage.md) decides which columns a record hash covers.
  A flag that differed by path would break the rule that an annotation record is identical from either path (research priority: medium).
- What is the canonical `_id` string of an annotation record, and of a link record?
  The identity is the `ANID`, heading, and heading type, and [ADR 0020](0020-record-hash-coverage.md) requires an ASCII key of at most 255 bytes built from upstream identifiers; the string form, with its escaping of heading text, is open.
  The adapter's own short record of `_id` templates would settle it.
  (research priority: medium)
- What does the repair rule do with the five bytes that Windows-1252 leaves undefined, 0x81, 0x8D, 0x8F, 0x90, and 0x9D?
  None has been seen in PubChem pages yet; the known-answer vectors have to fix the answer before the adapter ships (research priority: low).
- What are the default `fetch` value and the `auto` policy?
  The rule leaves them to a later record, and the choice decides which path most users get.
  We need to measure where the bulk path wins on requests, wall time, and bytes for realistic compound sets.
  Our cost model is built from the request sizes, batch times, and FTP transfer rate that our probes of 2026-11-27 measured (the 1,000-ID batch timed only on compound IDs 1 to 1,000, the FTP rate from one sample).
  At batches of 1,000, it puts bulk ahead on requests above about 360,000 compounds, on wall time only above about 10 million, and never on bytes.
  (research priority: high)
- How should PubChem compound data be labeled for licensing?
  The label our first design used, `LicenseRef-NCBI-public-domain`, is stronger than NCBI's own wording.
  NCBI says "NCBI itself places no restrictions on the use or distribution of the data", while some of those who submit data "may claim patent, copyright, or other intellectual property rights" ([NCBI policies](https://www.ncbi.nlm.nih.gov/home/about/policies/)).
  That choice is open and belongs to the license engine ([ADR 0030](0030-license-engine.md)).
  (research priority: high)
- How does `robots.txt` apply to the bulk host?
  NCBI's [`robots.txt`](https://ftp.ncbi.nlm.nih.gov/robots.txt) for `ftp.ncbi.nlm.nih.gov` is `User-agent: *` and `Disallow: /`, while PubChem's own pages direct bulk users to that host.
  [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.txt) scopes the protocol to "automatic clients known as crawlers", and says its rules "are not a form of access authorization".
  We read provsnap, which fetches named files, as not a crawler; a written answer from NCBI would settle the point.
  (research priority: medium)
- What host policy should `ftp.ncbi.nlm.nih.gov` get?
  It must cite a statement from NCBI, and NCBI's [general policies](https://www.ncbi.nlm.nih.gov/home/about/policies/) ask for 3 requests a second and off-hours runs for "any series of more than 100 requests", while PubChem's pages say 5 a second.
  (research priority: medium)
- Can NCBI's `updated-CIDs` and `killed-CIDs` lists, which its [compound README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README) places in each incremental directory, work as drift hints for `sync` and `check`?
  They are in the backlog for 0.2, and they would let a lock say which compounds changed since it was made without fetching them again.
  (research priority: medium)
- Does a property recomputation by PubChem mark the affected compounds as updated in the dump?
  A bulk run's `TIMESTAMP` would otherwise not reveal that values changed, and a `dated` tier would then overstate what the date tells a reader.
  (research priority: medium)
- Is `If-Range` with a `Last-Modified` date safe on this host?
  [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.txt), Section 13.1.5, allows an HTTP-date in `If-Range` only when "the client has no entity tag" and "the date is a strong validator", and Section 8.8.2.2 treats a `Last-Modified` date as strong only when the response's `Date` is "at least one second after" it.
  The condition should hold, because NCBI rewrites chunks hours before we read them, and the `.md5` and SHA-256 checks catch the rest.
  A test that checks the `Date` against `Last-Modified` before resuming would make the condition explicit.
  (research priority: low)
- Is the bulk path built and reviewed together with the API path, or after it?
  A proposal to split the PubChem work so that the bulk path and its cross-path test follow the API path is pending, not decided.
  (research priority: low)

## Related Decisions

- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, where PubChem's coverage centers on drug-design annotations and includes its bioactivity data.
- [ADR 0018](0018-canonical-json-and-number-domain.md): the value mapping that fixes each hashed column's type, whatever the path.
- [ADR 0019](0019-unicode-without-normalization.md): valid Unicode at the adapter boundary, and the exception for the repair rule of this record.
- [ADR 0020](0020-record-hash-coverage.md): the `_id` rules that the annotation key must follow.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the selection, which records headings and restrictions, and where missing compound IDs are listed.
- [ADR 0026](0026-as-of-tiers.md): the as-of tiers, and why a bulk record set is `dated` at best.
- [ADR 0027](0027-derivation-records.md): the parsers and the merge by compound, which run as derivations.
- [ADR 0030](0030-license-engine.md): the license engine and the registry of annotation-source labels.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the adapter protocol, whose planning step the linked compounds strain.
- [ADR 0033](0033-network-politeness.md): the rate limits and the host policies, including the one still to be written for the bulk host.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the User-Agent sent to PubChem and NCBI.
- [ADR 0037](0037-store-and-catalog-consistency.md): the disk preflight and resumed downloads that the bulk path uses.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem's bioactivities, with their per-assay and bulk paths.

## References

1. [README: PubChem Substance/Compound FTP Site Layout](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README).
   NCBI PubChem, undated.
   Accessed 2026-11-28.
2. [PubChem 2025 Update](https://academic.oup.com/nar/article/53/D1/D1516/7903595).
   Sunghwan Kim et al., Nucleic Acids Research 53(D1):D1516–D1525, 2025.
   Accessed 2026-11-28.
3. [PUG REST Documentation](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-rest.md).
   PubChem, NCBI, last updated September 15, 2026.
   Accessed 2026-11-28.
4. [PUG View](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/pug-view.md).
   PubChem, NCBI, last updated September 15, 2026.
   Accessed 2026-11-28.
5. [Downloading PubChem Data](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/downloads.md).
   PubChem, NCBI, last updated March 26, 2026.
   Accessed 2026-11-28.
6. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/programmatic-access.md).
   PubChem, NCBI, last updated May 19, 2025.
   Accessed 2026-11-28.
7. [An Update on PUG-REST: RESTful Interface for Programmatic Access to PubChem](https://academic.oup.com/nar/article/46/W1/W563/4990016).
   Sunghwan Kim et al., Nucleic Acids Research 46(W1):W563–W570, 2018.
   Accessed 2026-11-28.
8. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/dynamic-request-throttling.md).
   PubChem, NCBI, last updated August 19, 2026.
   Accessed 2026-11-28.
9. [PubChem annotation headings, JSON](https://pubchem.ncbi.nlm.nih.gov/rest/pug/annotations/headings/JSON).
   PubChem, NCBI, list as served on 2026-11-29.
   Accessed 2026-11-29.
10. [Index of /pubchem/Compound/CURRENT-Full/SDF](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/), with [README-Compound-SDF](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/README-Compound-SDF).
    NCBI PubChem, listing of 2026-11-28.
    Accessed 2026-11-28.
11. [Index of /pubchem/Compound](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/), with its Weekly and Monthly listings.
    NCBI PubChem, listings of 2026-11-28.
    Accessed 2026-11-28.
12. [README-Extras](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/Extras/README-Extras), with the [Compound/Extras listing](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/Extras/).
    NCBI PubChem, README modified 2026-04-15.
    Accessed 2026-11-28.
13. [PubChemPy](https://pypi.org/project/PubChemPy/).
    Python Package Index, version 1.0.5, September 8, 2025.
    Accessed 2026-11-28.
14. [PubChemPy `pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/main/pubchempy.py) and [advanced guide](https://raw.githubusercontent.com/mcs07/PubChemPy/main/docs/guide/advanced.md).
    Matt Swain, version 1.0.5.
    Accessed 2026-11-28.
15. [PubChemPy issue 119: Support PUG View API](https://github.com/mcs07/PubChemPy/issues/119).
    GitHub, opened 2025-07-30.
    Accessed 2026-11-29.
16. [webchem `R/pubchem.R`](https://raw.githubusercontent.com/ropensci/webchem/master/R/pubchem.R).
    rOpenSci, version 2.0.0.
    Accessed 2026-11-28.
17. [webchem `pc_sect` reference](https://docs.ropensci.org/webchem/reference/pc_sect.html).
    rOpenSci, webchem documentation.
    Accessed 2026-11-29.
18. [PubChemLite for Exposomics, version 3.3.0](https://zenodo.org/records/22953038).
    Luxembourg Centre for Systems Biomedicine and NCBI, Zenodo, 2026-09-25.
    Accessed 2026-11-29.
19. [PubChem SD File Formatted Data](https://ftp.ncbi.nlm.nih.gov/pubchem/specifications/pubchem_sdtags.txt).
    PubChem, NCBI, version 2.0.1, October 17, 2011.
    Accessed 2026-11-28.
20. [robots.txt for ftp.ncbi.nlm.nih.gov](https://ftp.ncbi.nlm.nih.gov/robots.txt).
    NCBI, last modified March 24, 2025.
    Accessed 2026-11-28.
21. [RFC 9309: Robots Exclusion Protocol](https://www.rfc-editor.org/rfc/rfc9309.txt).
    M.
    Koster et al., IETF, September 2022.
    Accessed 2026-11-28.
22. [Website and Data Usage Policies](https://www.ncbi.nlm.nih.gov/home/about/policies/).
    NCBI, undated.
    Accessed 2026-11-28.
23. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.txt).
    R.
    Fielding, M.
    Nottingham, J.
    Reschke (eds.), IETF, June 2022.
    Accessed 2026-11-28.
