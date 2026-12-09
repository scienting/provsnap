# ADR 0003: Provsnap Hosts Nothing; Locks Travel as Recipe plus Hashes

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap runs no server, mirror, registry, or download service.
A lock travels as a recipe plus hashes, from which anyone can rebuild the dataset from the providers and check every file and record, and a bundle adds the pinned bytes only where each record's license allows redistribution.
Where a lock or bundle goes is the user's choice.
We chose this because a hosted copy of the data behind provsnap's locks would make its operator a redistributor under every provider's terms, and because provsnap is sized for one developer and one workstation, with no hosted infrastructure.

## Context and Problem Statement

A lock pins data that provsnap does not own, and each provider sets its own terms.
Some records may be redistributed freely, some only with attribution or for noncommercial use, and some not at all.
The three sources of version 0.1 show the range.
The RCSB Protein Data Bank (RCSB PDB) makes its archive files, and the data from its programmatic APIs, available under the CC0 1.0 public domain dedication ([RCSB PDB usage policy](https://www.rcsb.org/pages/usage-policy)).
ChEMBL is licensed under Creative Commons Attribution-ShareAlike 3.0 Unported ([ChEMBL interface documentation](https://chembl.gitbook.io/chembl-interface-documentation/about); [ChEMBL release README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README)), so any adaptation that is distributed must carry the same license ([CC BY-SA 3.0 deed](https://creativecommons.org/licenses/by-sa/3.0/)).
PubChem's operator, the National Center for Biotechnology Information (NCBI), "places no restrictions on the use or distribution of the data contained therein".
It also warns that those who submit data "may claim patent, copyright, or other intellectual property rights in all or a portion of the data" ([NCBI policies and disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/); [PubChem FTP README](https://ftp.ncbi.nlm.nih.gov/pubchem/README)).
The references behind PubChem's annotations also carry license notes of their own, noncommercial ones among them.
A hosted copy of the data behind provsnap's locks would make its operator a redistributor under every one of those licenses.

Hosting also brings duties and costs of its own.
A service in the United States that stores material "at the direction of a user" keeps the safe harbor of section 512(c) of title 17 of the US Code only under conditions.
It must remove infringing material "expeditiously" once notified, register a designated agent with the Copyright Office, and adopt a policy for users who infringe repeatedly ([Cornell LII, section 512](https://www.law.cornell.edu/uscode/text/17/512); [U.S.
Copyright Office, DMCA Designated Agent Directory](https://www.copyright.gov/dmca-directory/)).
The maker of a database in the European Union has a right to prevent "extraction and/or re-utilization of the whole or of a substantial part" of its contents.
Re-utilization includes "on-line or other forms of transmission" ([Directive 96/9/EC, Article 7](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:31996L0009)).
Bandwidth is one running cost that grows with use.
Amazon S3 charges $0.09 per GB for the first 10 TB a month of transfer to the internet from US East (Northern Virginia), after a free 100 GB ([AWS price list, data transfer](https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/datatransfer/USD/current/datatransfer.json); [Amazon S3 pricing](https://aws.amazon.com/s3/pricing/)).
A 1 TB mirror downloaded ten times a month would cost about $900 a month in S3 egress alone, a figure that illustrates scale and was not measured.
Cloudflare R2 charges nothing for egress and $0.015 per GB-month of standard storage ([Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/)), so even R2, which charges nothing for egress, leaves a bill that grows with the data and someone to pay it.

Provsnap is also sized for one developer and one workstation, with no hosted infrastructure.

The question is how a lock can let anyone rebuild and check a dataset, including datasets that mix licenses, without provsnap or us hosting the data.

## Decision Drivers

- Nothing restricted travels: no record leaves the user's hands unless its license allows it.
- Anyone who holds a lock can check it without anything from us.
- Provsnap leaves no infrastructure to pay for, operate, secure, or keep online.
- We take on no exposure as a redistributor or as a host with takedown duties.
- Recipients who cannot fetch from the providers can still rebuild what the licenses allow.
- The user decides where a lock or bundle is published, and can use citable, archival venues.
- The design fits one developer and one workstation.

## Prior Art and Market

Research data is hosted today by general repositories, machine-learning hubs, and cloud programs, and each puts the responsibility for rights on the depositor.
Provsnap is not one of them; it produces the lock and the bundle that a user deposits in one of them.

- Zenodo, provided by CERN, launched in May 2013 ([About Zenodo](https://about.zenodo.org/)).
  It allows 50 GB per record by default, with "an additional allowance of up to 150GB" per user and higher quotas "on a case-by-case basis" ([Zenodo, Manage storage quota](https://help.zenodo.org/docs/deposit/manage-quota/); [Zenodo General Policies](https://about.zenodo.org/policies/)).
  It registers a DataCite digital object identifier (DOI) on publication, after which the files and DOI "CANNOT be modified", and each new version is a new record ([Zenodo, About records](https://help.zenodo.org/docs/deposit/about-records/)).
  Its terms make "The uploader … exclusively responsible for the content" ([Zenodo Terms of Use](https://about.zenodo.org/terms/)), and its policies say that users "must specify a license for all publicly available files" ([Zenodo General Policies](https://about.zenodo.org/policies/)).
- Figshare gives free accounts 20 GB of storage and a 20 GB maximum file size ([Figshare, Account Limits](https://info.figshare.com/user-guide/account-limits/)).
  Free accounts choose among CC0, CC BY, MIT, the GPL family, and Apache 2.0 ([Figshare, choosing a license](https://info.figshare.com/user-guide/how-to-choose-a-licence/)), so a share-alike dataset cannot be deposited there under its own license from a free account.
  Figshare's policies also state that "Content that you do not own" will be removed, and that DOIs are issued only when "all mandatory metadata, set by DataCite" is filled out ([Figshare Policies](https://info.figshare.com/user-guide/figshare-policies/)).
- Dryad accepts no files whose terms are incompatible with CC0 ([Dryad, File requirements](https://datadryad.org/help/requirements/files)) and, when no sponsor pays, charges a Data Publishing Charge from $150 for up to 5 GB to $12,162 for up to 2 TB, effective May 6, 2025 ([Dryad, Submission costs](https://datadryad.org/help/requirements/costs)).
  ChEMBL rows, under CC BY-SA 3.0, could not be deposited there.
- The Hugging Face Hub gives free accounts best-effort public storage and 100 GB of private storage, and PRO accounts up to 10 TB public ([Hugging Face, Storage limits](https://huggingface.co/docs/hub/storage-limits)).
  A dataset's license is recorded in its card metadata ([Hugging Face, Licenses](https://huggingface.co/docs/hub/repositories-licenses); [Dataset Cards](https://huggingface.co/docs/hub/datasets-cards)), and infringement notices go to a Digital Millennium Copyright Act (DMCA) address with a counter-notice process ([Hugging Face Content Policy](https://huggingface.co/content-policy)).
- Quilt stores "All package metadata and data … in your S3 buckets", with the stack "privately hosted in your AWS account" ([Quilt, Architecture](https://docs.quilt.bio/architecture.md)): the vendor ships software and the customer hosts the data, which is the same split we choose.
- AWS Open Data covers storage and "distribution costs such as egress" for openly licensed datasets accepted into its sponsorship program, while the data provider still manages the bucket ([AWS Open Data Sponsorship Program](https://aws.amazon.com/opendata/open-data-sponsorship-program/); [FAQs](https://aws.amazon.com/opendata/faqs/)).
  The Protein Data Bank (PDB) is already there, managed by the Worldwide Protein Data Bank (wwPDB) partnership, with annual snapshots since 2005 in a bucket readable with "No AWS account required" ([Registry of Open Data on AWS, PDB](https://registry.opendata.aws/pdb-3d-structural-biology-data/)).
- Content addressing, as in IPFS, names data by what it is rather than where it is: a content identifier "doesn't indicate where the content is stored" ([IPFS, Content Identifiers](https://docs.ipfs.tech/concepts/content-addressing/)).
  A provsnap lock shares that idea, with SHA-256 hashes in place of content identifiers (CIDs), and leaves the location to the user.

| Venue | Size per deposit | License constraint | DOI | Who answers for rights |
| --- | --- | --- | --- | --- |
| Zenodo | 50 GB per record, plus up to 150 GB per user, more on request | A license is required for public files | Yes, DataCite | The uploader |
| Figshare (free) | 20 GB storage, 20 GB per file | CC0, CC BY, MIT, GPL family, Apache 2.0 | Yes, DataCite | The depositor; content not owned is removed |
| Dryad | Up to 2 TB, charged by size | CC0 only | Yes | The depositor |
| Hugging Face Hub | Best-effort public; 100 GB private (free) | License in the dataset card | Optional | The uploader; DMCA process |
| Quilt | The customer's S3 bucket | The customer's choice | No | The customer |
| AWS Open Data | Sponsored storage and egress | Openly licensed data, on application | No | The data provider |
| Provsnap | Nothing hosted | Bundles carry only what each record's license allows | The user's venue | The user who publishes |

For the market, that division of duties, in which the user holds the data, means that a lab or company that adopts provsnap takes on no new vendor that holds its data.
A legal team can also review a recipe-and-hash design without reviewing a mirror.
Whether users value that over a convenience mirror is a question we have not yet put to them (see Open Questions and Further Research).

## Considered Options

1. Host nothing: a lock travels as recipe plus hashes, and license-gated bundles go wherever the user puts them (chosen).
2. A hosted service or mirror of the pinned data.
3. A mirror of the freely redistributable sources only, such as the PDB under CC0.
4. Recipe plus hashes only, with no bundles.

## Decision Outcome

We chose option 1.
It is the only option under which nothing restricted travels, nobody depends on a service we run, and a recipient who cannot reach a provider can still rebuild every record whose license lets it travel.

### Rules

- Provsnap runs no server, mirror, registry, or download service.
  Its store is on storage that the user controls.
- A lock travels as a recipe plus hashes.
  Anyone who holds it can rebuild the dataset from the providers themselves and check every file and record against it.
- A bundle packs a lock with the bytes it pins, for recipients who cannot or should not fetch from the providers.
  It carries bytes only where each record's license allows redistribution.
  A bundle lists whatever it leaves out, with the license and the reason, so a recipient knows what must still be fetched.
- A bundle is never trusted.
  Every blob and row in it is rehashed against the lock before use, and bundling does not change the snapshot ID.
- Where a lock or bundle goes is the user's choice: a Zenodo deposit for a citable record, object storage for a larger one, or a direct handoff.
- Provsnap reports license facts and gives no legal advice.

### Consequences

- Good: there is no infrastructure to pay for, operate, or secure, and no service whose outage could break existing locks.
- Good: records whose licenses forbid redistribution never travel in a bundle.
- Good: checking a lock needs nothing from us, so a reader's trust does not depend on ours.
- Bad: rebuilding from a lock depends on the providers.
  A lock cannot promise exact reconstruction from upstream when a provider keeps no archive of its past states, as we found for most of PubChem ([PubChem Compound FTP README](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README); [ADR 0004](0004-scope-of-0-1.md)).
  PubChem's assays are the exception, because PubChem serves past assay versions again ([ADR 0057](0057-pubchem-bioactivities.md)).
  Each record set carries an as-of tier that says how much of it can be rebuilt ([ADR 0026](0026-as-of-tiers.md)), and the user's own store, or a bundle, is the archive.
- Bad: the cost of storing and publishing a bundle falls on the user who publishes it.
- Risk: a bundle could carry a record it should not, if a license rule is wrong or missing.
  The license engine treats an unknown license as unverified, never as permissive, and an unverified record never travels ([ADR 0030](0030-license-engine.md)); the bundle's list of omissions shows what was held back.
- Risk: a provider could change its terms after a bundle is published.
  Every license rule carries the date it was checked, so a stale rule can be found and rechecked.

### Confirmation

- No network code exists yet; `src/provsnap/_net/`, once built, makes outbound requests only, through the single transport module ([ADR 0032](0032-httpx2-behind-one-transport-module.md)), and review of that batch checks that nothing listens.
- Bundle verification, including the rehash of every blob and row before use, is specified in [ADR 0038](0038-bundle-verification.md) and tested when bundles are built.
- Every license report and export must state that provsnap gives no legal advice ([ADR 0030](0030-license-engine.md)); tests check it when reports and exports are built.

## Pros and Cons of the Options

### Host Nothing; Recipe plus Hashes, with License-Gated Bundles

The lock names what to fetch and what it must hash to; a bundle adds the bytes that may travel.

- Good, because no restricted record travels, and nobody is a redistributor except the user, for what the licenses allow.
- Good, because there is no service to run and no takedown process to staff.
- Good, because a user can deposit a lock or bundle in a citable venue such as Zenodo, whose files cannot be modified after publication.
- Bad, because a rebuild depends on the providers' availability and archives.
- Bad, because each publisher of a bundle bears its storage and bandwidth.

### A Hosted Service or Mirror of the Pinned Data

We would serve copies of the data behind every lock.

- Good, because a rebuild would not depend on the providers.
- Bad, because the operator becomes a redistributor under every provider's terms, including share-alike and noncommercial ones, and takes on the duties of a host.
- Bad, because egress grows with use, and someone must pay, operate, and secure the service; an outage would break locks that point at it.
- Bad, because it contradicts our design, which has no hosted service and no hosted infrastructure.

### A Mirror of the Freely Redistributable Sources Only

Host only CC0 and attribution-only data, such as the PDB.

- Good, because the license exposure is small for CC0 data.
- Bad, because the PDB is already mirrored with annual snapshots on AWS Open Data by its own operators, so a second mirror adds cost and little value.
- Bad, because it still needs infrastructure, and the line between freely redistributable and restricted data moves when terms change.

### Recipe plus Hashes Only, with no Bundles

Never move bytes at all; every recipient fetches from the providers.

- Good, because it is simpler, and no license judgment is needed at export.
- Bad, because a source with no archive of past states, such as PubChem's annotations and compounds, could then never be rebuilt by anyone except the person who kept the bytes.
- Bad, because recipients without network access, such as air-gapped environments, could not rebuild anything.

## Open Questions and Further Research

- How far share-alike reaches: whether a merged table that contains ChEMBL rows under CC BY-SA 3.0 is an adaptation, and whether share-alike and noncommercial rows can share a distributed bundle.
  The CC BY-SA 3.0 deed says that if you "build upon the material, you must distribute your contributions under the same license" ([CC BY-SA 3.0 deed](https://creativecommons.org/licenses/by-sa/3.0/)); it does not say where a merge stops being a collection.
  Our license engine takes the conservative reading until counsel reviews the question, and a legal opinion would inform it.
  (research priority: high)
- Whether PubChem's own compound records may travel in a bundle.
  NCBI states that it "places no restrictions on the use or distribution of the data" while noting that those who submit data may claim rights in it ([NCBI policies and disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/)).
  The label we give PubChem's computed data is still open.
  (research priority: high)
- Whether the EU database right, or the United Kingdom's, bears on a user who publishes a bundle drawn from a European provider such as ChEMBL, and on what fraction counts as a "substantial part".
  The right attaches to databases whose makers are EU nationals or residents ([Directive 96/9/EC, Article 11](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:31996L0009)).
  ChEMBL is made by EMBL-EBI, the European Bioinformatics Institute of the European Molecular Biology Laboratory, in the United Kingdom.
  The United Kingdom left the EU in 2020 and keeps a database right of its own, and EMBL is an intergovernmental organization, so whether either right reaches ChEMBL is itself unclear.
  (research priority: medium)
- How large bundles are in practice.
  Our estimate, which we have not measured, is megabytes to a few gigabytes for snapshots selected by ID list, within Zenodo's 50 GB per record; we will measure bundle sizes when bundles are built.
  (research priority: medium)
- Whether users value "recipe and hash, no mirror" over a convenience mirror.
  Interviews with pharmaceutical and AI drug-discovery teams would tell us.
  (research priority: medium)
- Whether provsnap should help users deposit, for example by writing deposit metadata for Zenodo or a Hugging Face dataset card, without hosting anything itself.
  (research priority: low)

## Related Decisions

- [ADR 0002](0002-the-lockfile-is-the-product.md): the lockfile is the product, and there is no hosted service.
- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, sized for one developer and no hosted infrastructure.
- [ADR 0026](0026-as-of-tiers.md): the as-of tier that says how much of a record set can be rebuilt.
- [ADR 0030](0030-license-engine.md): the license engine that decides what a bundle may carry.
- [ADR 0038](0038-bundle-verification.md): how a bundle is verified before use.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem's assays, the one part of PubChem whose past versions upstream serves again.

## References

1. [RCSB PDB: Usage Policies](https://www.rcsb.org/pages/usage-policy).
   RCSB Protein Data Bank, undated.
   Accessed 2026-11-28.
2. [About (ChEMBL Interface Documentation)](https://chembl.gitbook.io/chembl-interface-documentation/about).
   EMBL-EBI, undated.
   Accessed 2026-11-28.
3. [ChEMBL FTP Directory, `latest/README`](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README).
   EMBL-EBI, release chembl_37.
   Accessed 2026-11-28.
4. [Deed: Attribution-ShareAlike 3.0 Unported](https://creativecommons.org/licenses/by-sa/3.0/).
   Creative Commons.
   Accessed 2026-11-28.
5. [Policies and Disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/).
   National Center for Biotechnology Information, undated.
   Accessed 2026-11-28.
6. [PubChem FTP README](https://ftp.ncbi.nlm.nih.gov/pubchem/README).
   National Center for Biotechnology Information, undated.
   Accessed 2026-11-28.
7. [17 U.S.
   Code § 512: Limitations on liability relating to material online](https://www.law.cornell.edu/uscode/text/17/512).
   Legal Information Institute, Cornell Law School.
   Accessed 2026-11-28.
8. [DMCA Designated Agent Directory](https://www.copyright.gov/dmca-directory/).
   U.S.
   Copyright Office, undated.
   Accessed 2026-11-28.
9. [Directive 96/9/EC of the European Parliament and of the Council of 11 March 1996 on the legal protection of databases](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:31996L0009).
   EUR-Lex, OJ L 77, 1996-03-27.
   Accessed 2026-11-28.
10. [AWS public pricing feed: data transfer](https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/datatransfer/USD/current/datatransfer.json).
    Amazon Web Services, published 2026-11-19.
    Accessed 2026-11-28.
11. [S3 Pricing](https://aws.amazon.com/s3/pricing/).
    Amazon Web Services, undated.
    Accessed 2026-11-28.
12. [Pricing: Cloudflare R2 docs](https://developers.cloudflare.com/r2/pricing/).
    Cloudflare, last updated 2026-10-30.
    Accessed 2026-11-28.
13. [About Zenodo](https://about.zenodo.org/).
    CERN, undated.
    Accessed 2026-11-28.
14. [Manage storage quota](https://help.zenodo.org/docs/deposit/manage-quota/).
    Zenodo, undated.
    Accessed 2026-11-28.
15. [General Policies v1.0](https://about.zenodo.org/policies/).
    Zenodo, CERN, version 1.0.
    Accessed 2026-11-28.
16. [About records](https://help.zenodo.org/docs/deposit/about-records/).
    Zenodo, undated.
    Accessed 2026-11-28.
17. [Terms of Use v1.3](https://about.zenodo.org/terms/).
    Zenodo, CERN, version 1.3.
    Accessed 2026-11-28.
18. [Account Limits](https://info.figshare.com/user-guide/account-limits/).
    Figshare, modified 2026-01-05.
    Accessed 2026-11-28.
19. [How to choose a licence](https://info.figshare.com/user-guide/how-to-choose-a-licence/).
    Figshare, modified 2026-09-17.
    Accessed 2026-11-28.
20. [Figshare Policies](https://info.figshare.com/user-guide/figshare-policies/).
    Figshare, modified 2026-11-25.
    Accessed 2026-11-28.
21. [File requirements](https://datadryad.org/help/requirements/files).
    Dryad, undated.
    Accessed 2026-11-28.
22. [Submission costs](https://datadryad.org/help/requirements/costs).
    Dryad, fees effective 2025-05-06.
    Accessed 2026-11-28.
23. [Storage limits](https://huggingface.co/docs/hub/storage-limits).
    Hugging Face, undated.
    Accessed 2026-11-28.
24. [Licenses](https://huggingface.co/docs/hub/repositories-licenses).
    Hugging Face, undated.
    Accessed 2026-11-28.
25. [Dataset Cards](https://huggingface.co/docs/hub/datasets-cards).
    Hugging Face, undated.
    Accessed 2026-11-28.
26. [Content Policy](https://huggingface.co/content-policy).
    Hugging Face, effective 2025-04-10.
    Accessed 2026-11-28.
27. [Architecture](https://docs.quilt.bio/architecture.md).
    Quilt Data, undated.
    Accessed 2026-11-28.
28. [Open Data Sponsorship Program](https://aws.amazon.com/opendata/open-data-sponsorship-program/).
    Amazon Web Services, undated.
    Accessed 2026-11-28.
29. [AWS Open Data Sponsorship Program FAQs](https://aws.amazon.com/opendata/faqs/).
    Amazon Web Services, undated.
    Accessed 2026-11-28.
30. [Protein Data Bank 3D Structural Biology Data](https://registry.opendata.aws/pdb-3d-structural-biology-data/).
    Registry of Open Data on AWS, managed by the wwPDB partnership, undated.
    Accessed 2026-11-28.
31. [Content Identifiers (CIDs)](https://docs.ipfs.tech/concepts/content-addressing/).
    IPFS Docs, undated.
    Accessed 2026-11-28.
32. [README: PubChem Substance/Compound FTP site layout](https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/README).
    National Center for Biotechnology Information, undated.
    Accessed 2026-11-28.
