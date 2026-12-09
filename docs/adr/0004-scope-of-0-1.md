# ADR 0004: The Scope of 0.1: Its Sources, and What Waits

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

Version 0.1 ships three source adapters, in order the RCSB PDB, PubChem, and ChEMBL, with the Python API, lock version 1, the license registry for the three sources, the Croissant export, and nine CLI commands.
It also lays five foundations that later features need: record dates, date windows, field roles, sequence records, and derivation records.
The RCSB PDB and PubChem are built and hardened first and must be fully usable in 0.1; PubChem's coverage centers on drug-design annotations and includes its bioactivities, through a per-assay path and a bulk path.
The scope otherwise stays as planned, ChEMBL included after them, with an optional bulk path for PubChem compounds.
ChEMBL stays because it is the only source whose record sets all rebuild from a lock, and the foundations belong in 0.1 because changing the record schema or the lock after release would change every hash.
No case study shapes 0.1, and sequence databases, signing, mirroring, leakage reports, splits, and property matching wait for later releases.

## Context and Problem Statement

Provsnap is sized for one developer, one workstation, and no hosted infrastructure ([ADR 0003](0003-provsnap-hosts-nothing.md)).
Within that size, our plan for 0.1 names the RCSB PDB and PubChem as the priority pair of sources, and ChEMBL third.
The plan left one question open: whether ChEMBL belongs in 0.1, at a cost of about 38 hours.
ChEMBL is the only one of the three whose record sets can all be rebuilt from a lock alone, because it archives every release.
PubChem's assay rows at pinned versions are the one PubChem exception ([ADR 0057](0057-pubchem-bioactivities.md)).

The three sources differ in the ways a lock has to handle.

- The RCSB PDB holds 263,479 experimental structures, with 1,062,058 computed models alongside them ([RCSB PDB homepage](https://www.rcsb.org/)).
  The data are CC0 1.0 ([RCSB PDB usage policy](https://www.rcsb.org/pages/usage-policy)).
  Metadata comes from the Data API, by REST or GraphQL, whose batch endpoints take "a maximum of 1000 IDs" ([RCSB Data API](https://data.rcsb.org/)), and selections from the Search API `v2` ([RCSB Search API](https://search.rcsb.org/)).
  RCSB set a limit of "500 requests per 10 seconds in Search and Data APIs", with HTTP 429 beyond it ([RCSB, Request rate limits, 2025-09-04](https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA); [RCSB Web APIs Overview](https://rcsb.org/pages/webservices)).
  The Data API page still says "There are currently no limits set on the requests rate" ([RCSB Data API](https://data.rcsb.org/)).
  Behind the APIs, the archive updates every Wednesday at 00:00 UTC ([wwPDB, PDB Archive Downloads](https://www.wwpdb.org/ftp/pdb-ftp-sites)), and a versioned archive, kept since October 2017, holds every major version of each entry ([wwPDB, PDB Versioned Archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site)).
  IDs move to 12 characters, such as `pdb_00001abc`, with the full transition on July 21, 2027 ([wwPDB, Extended IDs](https://www.wwpdb.org/documentation/new-format-for-pdb-ids)).
- PubChem holds 119 million compounds, 322 million substances, and 295 million bioactivities from more than 1,000 data sources ([PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595)).
  Its PUG-REST interface asks clients to send no more than 5 requests a second and 400 a minute, reports load in an `X-Throttling-Control` header, and rejects excess requests with HTTP 503 ([Kim et al. 2018, PUG-REST](https://academic.oup.com/nar/article/46/W1/W563/4990016)).
  PUG-View serves the annotations under the same limits ([Kim et al. 2019, PUG-View](https://www.ebi.ac.uk/europepmc/webservices/rest/PMC6688265/fullTextXML)).
  Its bulk `CURRENT-Full` directory is "a 'running' full dump that is updated daily", holding the database "in its most recent state" ([PubChem Compound FTP README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README)).
  The FTP site kept only five weekly and four monthly increments on 2026-11-28 ([PubChem Compound FTP listings](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/)).
  We found no archive of PubChem's past states.
- ChEMBL publishes numbered releases; the FTP site keeps every one, from `chembl_01` to `chembl_37`, the latest dated 2026-05-29, each with a compressed SQLite dump (5.4 GB for release 37) and a `checksums.txt` of SHA-256 hashes ([ChEMBL releases listing](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/); [ChEMBL 37 README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/README); [ChEMBL 37 announcement](https://chembl.blogspot.com/2026/05/chembl-37-is-here-bigger-cleaner-and.html)).
  ChEMBL 37 holds 2,921,148 distinct compounds and 24,527,044 activities ([ChEMBL 37 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/chembl_37_release_notes.txt)), and its data are under CC BY-SA 3.0 Unported ([ChEMBL interface documentation](https://chembl.gitbook.io/chembl-interface-documentation/about)).
  The ChEMBL team describes "33 separate major releases" by 2023, on "a defined release cycle" ([Zdrazil et al. 2024](https://academic.oup.com/nar/article/52/D1/D1180/7337608)).

The RCSB PDB and PubChem are the sources that the drug-design work we build for depends on most, so we now require both to be fully usable in 0.1 rather than merely present, and we build and harden them first.
For PubChem, the annotations that matter most are those of drug design: toxicity, solubility, LogP, pKa, and related measurements, read by heading across PubChem ([ADR 0035](0035-pubchem-fetch-paths.md)).
Our census on 2026-11-29 read every page of 32 candidate headings and their 13 "(Complete)" variants in 331 requests: `Toxicity Summary` is 12 pages, about 11,700 annotations, `Dissociation Constants` 14, `LogP` 43, and `Solubility` 74 ([ADR 0035](0035-pubchem-fetch-paths.md)).
PubChem's bioactivity data are a main reason provsnap exists; PubChem counts 295 million of them in its BioAssays ([PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595)) and serves them as BioAssay data rather than as annotations ([ADR 0057](0057-pubchem-bioactivities.md)).

Beyond the sources, our plan also tied some choices, such as which PubChem annotation sources get license rules, to a first case study, and no case study has been chosen.
We now give each PubChem annotation source a reviewed license label as it is reviewed, with the sources of the drug-design headings first as our working plan ([ADR 0030](0030-license-engine.md)).
The plan had also left PubChem's bulk files for 0.3, and we later researched them as a way to make fewer API calls.

The wider question is what 0.1 must contain so that its lock format holds for later releases, and what can wait.

## Decision Drivers

- Version 0.1 includes a source that rebuilds from the lock alone.
- Anything that changes the record schema or the lock goes into 0.1, because changing it after release would change every hash.
- The work fits one developer, with time for verification and review.
- No adapter or feature is shaped around one study before a study is chosen.
- The sources that drug-design work depends on most, the RCSB PDB and PubChem, are fully usable in 0.1, with PubChem's drug-design annotations and bioactivity data.
- PubChem's request limits should not make large compound selections impractical.
- Later releases add adapters and transforms, not lock fields.

## Prior Art and Market

Existing Python clients already cover access to these sources.
None of their pages that we read describes recording the hash, the source release, or the license of what a client fetches.

| Client | Sources | License | Latest release we saw | What it records about a fetch |
| --- | --- | --- | --- | --- |
| gget | Many genomic databases; `gget pdb` queries one PDB ID ([gget, PDB command](https://scverse.org/gget/en/pdb.html)) | BSD-2-Clause | 0.30.8, 2026-06-28 ([PyPI](https://pypi.org/project/gget/)) | Nothing documented |
| BioServices | About 40 web services, including PDB, UniProt, ChEMBL, and PubChem ([documentation](https://bioservices.readthedocs.io/en/main/)) | GPLv3 ([BioServices license file](https://raw.githubusercontent.com/cokelaer/bioservices/main/LICENSE)) | 1.16.1, 2026-11-23 | Nothing documented |
| `chembl_webresource_client` | ChEMBL web services; "caches all results" locally ([repository](https://github.com/chembl/chembl_webresource_client)) | Apache Software License | 0.10.9, 2024-02-26 ([PyPI](https://pypi.org/pypi/chembl-webresource-client/json)) | A cache, not a pin |
| PubChemPy | PubChem PUG-REST ([documentation](https://docs.pubchempy.org/en/latest/)) | MIT | 1.0.5, 2025-09-08 ([PyPI](https://pypi.org/project/PubChemPy/)) | Nothing documented |
| `rcsb-api` | RCSB Search, Data, and Model APIs ([repository](https://github.com/rcsb/py-rcsb-api)) | MIT | 1.7.3, 2026-05-05 ([PyPI](https://pypi.org/pypi/rcsb-api/json)) | Nothing documented; throttles to 10 requests a second for Search and 20 for Data by default ([configuration](https://rcsbapi.readthedocs.io/en/latest/config/custom_configuration.html)) |
| Provsnap 0.1 | RCSB PDB, PubChem, ChEMBL | Apache-2.0 | Not released | SHA-256 hash, release, and license of every file and record |

The gget client, which is "part of the scverse® project" ([gget repository](https://github.com/pachterlab/gget)), is the client that [ADR 0002](0002-the-lockfile-is-the-product.md) names when it says provsnap should not become another client library.

**Why UniProt comes next:** UniProt publishes "every 8 weeks" ([UniProt 2025](https://academic.oup.com/nar/article/53/D1/D609/7902999)).
Release 2026_04, of 2026-11-04, holds 576,073 Swiss-Prot and 153,646,132 TrEMBL entries and 227,086,028 UniRef100 clusters ([UniProt release notes 2026_04](https://ftp.uniprot.org/pub/databases/uniprot/current_release/relnotes.txt)), under CC BY 4.0 ([UniProt LICENSE](https://ftp.uniprot.org/pub/databases/uniprot/LICENSE)).
It is the first full sequence database after 0.1, in 0.2, because our plan expected UniProt to archive every release under CC BY 4.0.
Its archive is shorter than that: "Archives of each release are kept for 2 years", and "For older releases only major and first releases of each year are kept" ([UniProt previous releases README](https://ftp.uniprot.org/pub/databases/uniprot/previous_releases/README)).

**What waits, and how large it is:** The AlphaFold Protein Structure Database covers "over 214 million" protein sequences, and its full set is about 23 TiB on Google Cloud Storage ([Varadi et al. 2024](https://academic.oup.com/nar/article/52/D1/D368/7337620)).
Bulk mirroring of whole archives waits for 0.3 because fetching by ID list, and for PubChem by heading, covers the first use cases.

For the market, the three 0.1 sources supply structures, compounds, and bioactivities.
A team that builds a benchmark from them can lock it with 0.1; a team that needs sequence databases or binding-affinity data from BindingDB waits for 0.2.

## Considered Options

1. The plan's scope, ChEMBL included, with the RCSB PDB and PubChem first and fully usable, and an optional PubChem bulk path for compounds (chosen).
2. The PDB and PubChem alone, with ChEMBL in 0.2.
3. Hardening one adapter first, for a first case study.
4. All PubChem bulk files in 0.3, as first planned.

## Decision Outcome

We chose option 1.
It gives 0.1 a source that rebuilds from the lock alone, and puts every change to the record schema and the lock before the first release.
It puts first the two sources that drug-design work needs most, with the PubChem data that drug design uses, and shapes nothing around a single study.

### Rules

- Version 0.1 ships three source adapters: first the RCSB PDB, then PubChem, then ChEMBL.
- The RCSB PDB and PubChem are the priority of 0.1: they are built and hardened first, and both must be fully usable in it.
  ChEMBL still ships in 0.1, as planned, after them.
- PubChem's 0.1 coverage centers on drug-design annotations, selected by heading, with parsers for their main sources ([ADR 0027](0027-derivation-records.md), [ADR 0035](0035-pubchem-fetch-paths.md)).
- PubChem's bioactivities are in the scope of 0.1, through both paths of [ADR 0057](0057-pubchem-bioactivities.md): per assay at pinned versions by default, and the bulk bioactivity file as a path a recipe may choose.
- Version 0.1 also ships the Python API ([ADR 0011](0011-public-api-shape.md)), lock version 1, the license registry for the three sources, with a reviewed label for each PubChem source as it is reviewed, and the Croissant export.
- The CLI has nine commands: `lock`, `sync`, `bundle`, `verify`, `diff`, `licenses`, `export`, `gc`, and `derive`.
- Version 0.1 lays five foundations: record dates, date windows, field roles, sequence records, and derivation records.
- The scope stays as planned, ChEMBL included.
  Time saved during the build goes into verification and review depth, not new features.
- Two additions change that scope: an optional bulk path for PubChem compounds ([ADR 0035](0035-pubchem-fetch-paths.md)), and PubChem's bioactivities with both their paths ([ADR 0057](0057-pubchem-bioactivities.md)).
- Apart from the RCSB PDB and PubChem coming first, 0.1 is built evenly as specified, and no adapter or feature is hardened ahead of the others for a particular study.
- These wait for later releases:

| Left out of 0.1 | Lands in |
| --- | --- |
| UniProtKB and UniRef, the first sequence databases after 0.1, and BindingDB | 0.2 |
| Selection by another source's output in a recipe | 0.2 |
| The drift monitor, `check` | 0.2 |
| S3 and R2 store backends | 0.2 |
| Built-in signing | 0.3 |
| Bulk mirroring of whole archives: PubChem Substance and BioAssay, the PDB, and the AlphaFold Protein Structure Database | 0.3 |
| Leakage reports, split generation, and property matching | 0.2, 0.4, and 0.5 |
| A Model Context Protocol (MCP) server, air-gapped installs, and workflow plugins | 0.5 |
| Windows | Not planned |

- Property matching, when it arrives in 0.5, means both a matched-set derivation with a balance report and a property-balance option on the split derivations.
  In 0.1 it needs only that the `property` role carries a `unit` and a `method`.

### Consequences

- Good: ChEMBL makes 0.1 able to rebuild a dataset from a lock with no bundle at all.
- Good: the five foundations change the record schema or the lock, so they belong in 0.1, because the same change after release would change every hash.
  Later releases then add adapters and transforms, not lock fields.
- Bad: ChEMBL costs about 38 hours, and its SQLite release is a multi-gigabyte download (a compressed 5.4 GB for release 37), so its live tests are heavy downloads.
- Bad: the bulk path adds work, and its live tests are heavy downloads.
- Bad: PubChem's bioactivities add a second PubChem adapter path, per assay with paging and depositor parsers, and a bulk path whose live runs download about 3.04 GB each ([ADR 0057](0057-pubchem-bioactivities.md)).
- Bad: reviewed labels for PubChem's annotation sources, and parsers for the main drug-design sources, add work that the earlier plan did not hold.
- Neutral: the platforms of 0.1 are set in [ADR 0007](0007-supported-platforms-and-python-versions.md), and the release's milestones in [ADR 0052](0052-milestones-with-local-exit-criteria.md).
- Bad: ChEMBL is built after the RCSB PDB and PubChem, so the 0.1 release waits on the last of the three, and any slip in the first two delays it.
- Risk: a recipe that reaches beyond the labeled sources meets sources that have no label yet, so its license report could be mostly unverified.
  Which sources are labeled by 0.1 is open; our working plan starts with the drug-design headings (see Open Questions and Further Research).

### Confirmation

- The scope is checked by the milestones' exit criteria ([ADR 0052](0052-milestones-with-local-exit-criteria.md)) and by the 0.1 acceptance criteria in our plan, such as a ChEMBL record set rebuilt on an empty store from the lock alone with matching root hashes.
- The CLI contract test, written with the CLI skeleton, will fix the nine commands with their exit codes and `--json` output ([ADR 0012](0012-typer-with-a-cli-contract-test.md)).
- The five foundations are fixed by the lock specification and its known-answer vectors ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Review of each batch checks that no adapter other than the RCSB PDB and PubChem is hardened ahead of the others; no automated check exists.
- The lock specification draft and the recipe model in `src/provsnap/_core/recipe.py` still select PubChem annotations per compound; both will be revised to match the selection by heading of [ADR 0035](0035-pubchem-fetch-paths.md).

## Pros and Cons of the Options

### The Plan's Scope, with the RCSB PDB and PubChem First

- Good, because 0.1 exercises every as-of tier: ChEMBL record sets are `exact` and rebuild from the lock alone, and mmCIF files from the PDB's versioned archive are `membership`.
  PubChem's bulk compounds are `dated` at best, and its API record sets are `forward`, except pinned assay rows, which are `exact`, so the lock detects drift ([ADR 0026](0026-as-of-tiers.md)).
- Good, because the bulk path lets large compound selections avoid most PUG-REST requests, and the request ceiling that would otherwise refuse them.
- Good, because the RCSB PDB and PubChem, with drug-design annotations and bioactivity data, are usable for real work at the first release.
- Bad, because it is the largest of the options, and the bulk path, the parsers, the source labels, and the bioactivity data make the PubChem milestone longer.

### The PDB and PubChem Alone, with ChEMBL in 0.2

- Good, because it saves about 38 hours.
- Bad, because 0.1 would then rebuild from a lock without a bundle only PubChem's pinned assay rows, on one day's evidence of byte stability, and rebuilding from the lock alone is the strongest claim a lock can make.
- Bad, because ChEMBL's bioactivity data would wait for 0.2.

### Hardening One Adapter First, for a First Case Study

- Good, because a real study would show which features matter most.
- Bad, because no case study has been chosen, and we chose to shape no adapter around one study.
- Bad, because shaping the lock around one study risks fields that the next study does not need.
  Such fields can no longer change after release without changing every hash.

### All PubChem Bulk Files in 0.3, as First Planned

- Good, because 0.1 would be smaller.
- Bad, because large compound selections would run into PubChem's policy against bulk use of PUG-REST and the planner's request ceiling.
- Neutral, because we chose the optional bulk path for compounds in 0.1, and kept the mirroring of whole archives in 0.3.

## Open Questions and Further Research

- Which PubChem sources get license labels by 0.1, and in what order.
  Every annotation source and bioactivity depositor gets a reviewed label as it is reviewed ([ADR 0030](0030-license-engine.md)); which are done by 0.1 is open, and our working plan starts with the sources of the drug-design headings.
  (research priority: high)
- Which headings make up the drug-design coverage of 0.1, and which sources and parsers each needs.
  Our priorities are toxicity headings such as `Toxicity Summary`, `Toxicity Data`, `Human Toxicity Values`, `Non-Human Toxicity Values`, and `Hepatotoxicity`, then `Solubility`, `LogP`, `Dissociation Constants` for pKa, and the related `Caco2 Permeability`; this is not a final list.
  Our census measured these and other candidates, with their sources, licenses, and value formats, and the list will be fixed from it; it is not fixed yet ([ADR 0035](0035-pubchem-fetch-paths.md)).
  (research priority: medium)
- What "fully usable" requires for the RCSB PDB and PubChem, so that review can tell when each is done.
  A list of the recipes each must serve end to end, written before the PubChem milestone, would let review check the priority.
  (research priority: medium)
- Whether the 0.3 mirroring of PubChem BioAssay, listed above, still describes work that remains once 0.1 reads bioactivities per assay and from the bulk file ([ADR 0057](0057-pubchem-bioactivities.md)).
  (research priority: low)
- How PubChem's own computed data should be labeled in the license registry.
  NCBI says it "places no restrictions on the use or distribution of the data" while those who submit data "may claim" rights ([NCBI policies and disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/)), and the label stays an open decision for the license milestone.
  (research priority: high)
- The default of the PubChem `fetch` option (`api`, `bulk`, or `auto`) and the policy of `auto` are still to be set by a record in the PubChem milestone's specification ([ADR 0035](0035-pubchem-fetch-paths.md)).
  (research priority: medium)
- Whether the PubChem milestone should be split into an API part and a bulk part, to keep each review batch small; this is proposed and not yet decided.
  (research priority: low)
- Whether UniProt can still be pinned exactly in 0.2.
  UniProt keeps each release for two years and, after that, only major and first releases of each year.
  We would read the retention policy against the release history in `previous_releases/` before the 0.2 adapter is designed.
  (research priority: high)
- Whether RCSB's published rate limit is the 500 requests per 10 seconds of its 2025 announcement, given that the Data API page still says there is no limit; our host policy should follow the stricter reading until RCSB clarifies.
  (research priority: low)
- Which features a first case study actually needs from 0.2, once one is chosen; our plan says that whatever it needs and 0.1 lacks sets the order of 0.2.
  (research priority: medium)

## Related Decisions

- [ADR 0002](0002-the-lockfile-is-the-product.md): every feature writes into the lock or checks against it.
- [ADR 0003](0003-provsnap-hosts-nothing.md): no hosted infrastructure, which bounds the scope.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): the platforms of 0.1.
- [ADR 0011](0011-public-api-shape.md): the Python API that 0.1 ships.
- [ADR 0026](0026-as-of-tiers.md): the as-of tiers that the three sources show.
- [ADR 0027](0027-derivation-records.md): derivation records, one of the five foundations.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem fetch paths, including the bulk path.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL query contract.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the milestones of 0.1.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem's bioactivities in 0.1, per assay and from the bulk file.

## References

1. [RCSB PDB: Homepage](https://www.rcsb.org/).
   RCSB Protein Data Bank, counts as of 2026-11-25.
   Accessed 2026-11-28.
2. [RCSB PDB Data API: Understanding and Using](https://data.rcsb.org/).
   RCSB Protein Data Bank, undated.
   Accessed 2026-11-28.
3. [RCSB PDB Search API: Understanding and Using](https://search.rcsb.org/).
   RCSB Protein Data Bank, API v2, undated.
   Accessed 2026-11-28.
4. [Request rate limits](https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA).
   Jose Duarte, RCSB API announcements, 2025-09-04.
   Accessed 2026-11-28.
5. [Web APIs Overview](https://rcsb.org/pages/webservices).
   RCSB Protein Data Bank, last updated 2026-04-10.
   Accessed 2026-11-28.
6. [PDB Archive Downloads](https://www.wwpdb.org/ftp/pdb-ftp-sites).
   Worldwide Protein Data Bank, undated.
   Accessed 2026-11-28.
7. [PDB Versioned Archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site).
   Worldwide Protein Data Bank, undated.
   Accessed 2026-11-28.
8. [Transition to Extended IDs and the PDB Beta Archive](https://www.wwpdb.org/documentation/new-format-for-pdb-ids).
   Worldwide Protein Data Bank, undated.
   Accessed 2026-11-28.
9. [RCSB PDB: Usage Policies](https://www.rcsb.org/pages/usage-policy).
   RCSB Protein Data Bank, undated.
   Accessed 2026-11-28.
10. [PubChem 2025 update](https://academic.oup.com/nar/article/53/D1/D1516/7903595).
    Kim et al., Nucleic Acids Research 53(D1), 2025.
    Accessed 2026-11-28.
11. [An update on PUG-REST: RESTful interface for programmatic access to PubChem](https://academic.oup.com/nar/article/46/W1/W563/4990016).
    Kim et al., Nucleic Acids Research 46(W1), 2018.
    Accessed 2026-11-28.
12. [PUG-View: programmatic access to chemical annotations integrated in PubChem](https://www.ebi.ac.uk/europepmc/webservices/rest/PMC6688265/fullTextXML).
    Kim et al., Journal of Cheminformatics 11, 2019-08-09.
    Accessed 2026-11-28.
13. [README: PubChem Substance/Compound FTP site layout](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README).
    National Center for Biotechnology Information, undated.
    Accessed 2026-11-28.
14. [Index of /pubchem/Compound](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/).
    National Center for Biotechnology Information, listing as served on 2026-11-28.
    Accessed 2026-11-28.
15. [Index of /pub/databases/chembl/ChEMBLdb/releases](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/).
    EMBL-EBI, listing as served on 2026-11-28.
    Accessed 2026-11-28.
16. [ChEMBL FTP Directory, `chembl_37/README`](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/README).
    EMBL-EBI, ChEMBL 37.
    Accessed 2026-11-28.
17. [ChEMBL 37 is here: bigger, cleaner, and smarter about protein degradation](https://chembl.blogspot.com/2026/05/chembl-37-is-here-bigger-cleaner-and.html).
    Barbara Zdrazil, ChEMBL blog, 2026-05-29.
    Accessed 2026-11-28.
18. [ChEMBL database version ChEMBL37 release notes](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/chembl_37_release_notes.txt).
    EMBL-EBI, prepared 2026-05-01.
    Accessed 2026-11-28.
19. [About (ChEMBL Interface Documentation)](https://chembl.gitbook.io/chembl-interface-documentation/about).
    EMBL-EBI, undated.
    Accessed 2026-11-28.
20. [The ChEMBL Database in 2023: a drug discovery platform spanning multiple bioactivity data types and time periods](https://academic.oup.com/nar/article/52/D1/D1180/7337608).
    Zdrazil et al., Nucleic Acids Research 52(D1), 2024.
    Accessed 2026-11-28.
21. [gget pdb](https://scverse.org/gget/en/pdb.html).
    gget documentation, scverse, undated.
    Accessed 2026-11-28.
22. [gget](https://pypi.org/project/gget/).
    PyPI, version 0.30.8, 2026-06-28.
    Accessed 2026-11-28.
23. [scverse/gget](https://github.com/pachterlab/gget).
    GitHub, undated.
    Accessed 2026-11-28.
24. [BioServices documentation](https://bioservices.readthedocs.io/en/main/).
    BioServices project, version 1.16.1, 2026-11-23.
    Accessed 2026-11-28.
25. [BioServices LICENSE](https://raw.githubusercontent.com/cokelaer/bioservices/main/LICENSE).
    BioServices project, GitHub.
    Accessed 2026-11-28.
26. [chembl/chembl_webresource_client](https://github.com/chembl/chembl_webresource_client).
    EMBL-EBI, GitHub, undated.
    Accessed 2026-11-28.
27. [chembl-webresource-client, PyPI JSON metadata](https://pypi.org/pypi/chembl-webresource-client/json).
    PyPI, version 0.10.9, 2024-02-26.
    Accessed 2026-11-28.
28. [PubChemPy 1.0.5 documentation](https://docs.pubchempy.org/en/latest/).
    PubChemPy project, version 1.0.5.
    Accessed 2026-11-28.
29. [PubChemPy](https://pypi.org/project/PubChemPy/).
    PyPI, version 1.0.5, 2025-09-08.
    Accessed 2026-11-28.
30. [rcsb/py-rcsb-api](https://github.com/rcsb/py-rcsb-api).
    RCSB Protein Data Bank, GitHub, undated.
    Accessed 2026-11-28.
31. [rcsb-api, PyPI JSON metadata](https://pypi.org/pypi/rcsb-api/json).
    PyPI, version 1.7.3, 2026-05-05.
    Accessed 2026-11-28.
32. [Customizing Configuration Settings](https://rcsbapi.readthedocs.io/en/latest/config/custom_configuration.html).
    rcsb-api documentation, undated.
    Accessed 2026-11-28.
33. [UniProt: the Universal Protein Knowledgebase in 2025](https://academic.oup.com/nar/article/53/D1/D609/7902999).
    UniProt Consortium, Nucleic Acids Research 53(D1), 2025.
    Accessed 2026-11-28.
34. [UniProt Release 2026_04](https://ftp.uniprot.org/pub/databases/uniprot/current_release/relnotes.txt).
    UniProt Consortium, 2026-11-04.
    Accessed 2026-11-28.
35. [UniProt LICENSE](https://ftp.uniprot.org/pub/databases/uniprot/LICENSE).
    UniProt Consortium, undated.
    Accessed 2026-11-28.
36. [UniProt previous releases README](https://ftp.uniprot.org/pub/databases/uniprot/previous_releases/README).
    UniProt Consortium, dated 2021-04-07 in its listing.
    Accessed 2026-11-28.
37. [AlphaFold Protein Structure Database in 2024: providing structure coverage for over 214 million protein sequences](https://academic.oup.com/nar/article/52/D1/D368/7337620).
    Varadi et al., Nucleic Acids Research 52(D1), 2024.
    Accessed 2026-11-28.
38. [Policies and Disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/).
    National Center for Biotechnology Information, undated.
    Accessed 2026-11-28.
