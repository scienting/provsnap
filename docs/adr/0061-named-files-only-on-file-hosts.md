# ADR 0061: Named Files Only, Never a Listing, on the File Hosts of NCBI and EMBL-EBI

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

On `ftp.ncbi.nlm.nih.gov` and `ftp.ebi.ac.uk`, provsnap fetches only the named files that NCBI and EMBL-EBI publish for bulk download, and it never lists, walks, or crawls a directory on either host.
We read the `Disallow: /` that both hosts serve in their `robots.txt` as a rule for crawlers, which provsnap is not.
We read it that way because the robots standard addresses clients that recursively traverse links, and because both providers send their bulk users to these hosts.
A host policy marks such a host as serving named files only, and the network edge refuses any request or redirect hop that asks that host for a directory.

## Context and Problem Statement

Provsnap reads files from these two hosts in four places:

- PubChem's optional bulk path for compounds reads the SDF chunks of NCBI's full compound dump, with their `.md5` files and `CID-Date.gz` ([ADR 0035](0035-pubchem-fetch-paths.md)).
- PubChem's bulk bioactivity path reads one file, `Bioassay/Extras/bioactivities.tsv.gz` ([ADR 0057](0057-pubchem-bioactivities.md)).
- Every writer of a lock that selects PubChem assays, on the per-assay path as on the bulk path, reads PubChem's list of revoked assays, `Bioassay/Extras/RevokedAids.gz`, so that an assay that PubChem no longer serves is recorded as removed.
  That rule comes from our ruling on selecting PubChem assays by target, which a later record will hold.
- ChEMBL is read from a release archive that EMBL-EBI publishes on its file host ([ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md)).

The providers point bulk users to these hosts.
PubChem's [throttling page](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling) says: "If you need to download a large amount of data from PubChem, please check if the desired data is available for bulk download at the PubChem FTP site (https://ftp.ncbi.nlm.nih.gov/pubchem/)".
PubChem's [downloads page](https://pubchem.ncbi.nlm.nih.gov/docs/downloads) adds that the area "Historically" used FTP "but now HTTP access is preferred", and refers users to "the README file in that directory" for what each directory holds.
ChEMBL's [downloads page](https://chembl.gitbook.io/chembl-interface-documentation/downloads) lists `https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/` for its database downloads, which include SQLite, MySQL, and PostgreSQL versions of the database.

Both hosts also ask not to be fetched by robots.
On 2026-11-28, the [`robots.txt` of NCBI's host](https://ftp.ncbi.nlm.nih.gov/robots.txt) and [that of the EMBL-EBI host](https://ftp.ebi.ac.uk/robots.txt) each read `User-agent: *` and `Disallow: /`.
RFC 9309, the Robots Exclusion Protocol, lets service owners control access by "automatic clients known as crawlers", which "recursively traverse links".
It adds that "These rules are not a form of access authorization" ([RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html)).
The [terms of the EMBL-EBI file host](https://ftp.ebi.ac.uk/TermsOfUse.txt) say that "EMBL-EBI employs protective mechanisms to prevent excessive downloads from impacting overall service quality", without saying what those mechanisms count.

A directory on these hosts is served as a generated listing page, whose links lead to further listings.
Reading such pages to find files is what a crawler does, and a defect in an adapter could turn one listing into a walk of a large tree.
Apache, which serves NCBI's host according to the `Server` header we saw, redirects a request for a directory that lacks its trailing slash to the same address with the slash added, by default ([Apache `mod_dir`, `DirectorySlash`](https://httpd.apache.org/docs/2.4/mod/mod_dir.html)).
So a request that names a directory without a slash comes back as a redirect to a listing.

[ADR 0033](0033-network-politeness.md) left open how `robots.txt` applies to the file hosts, including "a ban on recursive listing walks".
[ADR 0035](0035-pubchem-fetch-paths.md) noted, among its risks, that NCBI changed the number of records per SDF chunk in November 2019, and suggested that the planner read chunk ranges from the directory listing.

So the question this record answers is what provsnap may request from the file hosts of NCBI and EMBL-EBI, given the `Disallow: /` that both serve.

## Decision Drivers

- Provsnap fetches what the providers publish for bulk download, from the hosts they send bulk users to.
- Provsnap behaves as a client that fetches the files its user's recipe needs, never as a crawler.
- No code path can turn a fetch into a walk of a provider's directory tree, even through a defect in an adapter or a redirect.
- The rule is enforced in the network edge, below every adapter.
- The rule can be tested offline, against a scripted server.

## Prior Art and Market

Tools that fetch from the web split on whether they traverse links.

- **The standard:** RFC 9309 addresses crawlers that "recursively traverse links", and is "not a form of access authorization" ([RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html)).
- **GNU Wget 1.25.0:** "Wget honors RES when downloading recursively", where RES is the robot exclusion standard, and `wget -e robots=off` turns it off ([GNU Wget manual](https://www.gnu.org/software/wget/manual/wget.html)).
- **Scrapy:** The crawler framework generates projects that obey `robots.txt` ([Scrapy settings](https://docs.scrapy.org/en/latest/topics/settings.html)).
- **Google's user-triggered fetchers:** Google separates its crawlers from fetchers that act on a user's request, and says: "Because the fetch was requested by a user, these fetchers generally ignore robots.txt rules" ([Google, user-triggered fetchers](https://developers.google.com/search/docs/crawling-indexing/google-user-triggered-fetchers)).

| Tool | Reads `robots.txt` | When |
| --- | --- | --- |
| RFC 9309 | Applies to crawlers | Clients that recursively traverse links |
| GNU Wget 1.25.0 | Yes | When downloading recursively, unless `robots=off` |
| Scrapy, generated project | Yes | Every crawl, by the generated settings |
| Google's user-triggered fetchers | Generally no | A fetch requested by a user |
| Provsnap, on the file hosts of NCBI and EMBL-EBI | No | Never lists or crawls; fetches named files only |

Provsnap sits with the fetchers that act on a user's request: a recipe names what a study needs, the adapter turns it into file names, and nothing is discovered by following links.
Unlike Wget, provsnap has no recursive mode to turn on.
The people who care are the providers, whose hosts carry the load, and researchers who need bulk files that the providers publish only on these hosts.

## Considered Options

1. Named files only, never a listing or a crawl, enforced in the network edge (chosen).
2. Ask the providers first, and fetch nothing from these hosts until they answer.
3. Treat `Disallow: /` as binding, and fetch nothing from these hosts.
4. Named files, and directory listings fetched by name, never recursively.

## Decision Outcome

We chose option 1.
It keeps the bulk paths that the providers themselves recommend, and it keeps provsnap out of the class of clients that RFC 9309 addresses, because provsnap never follows a link or reads a listing.
Enforcing it in the network edge, on every request and every redirect hop, means that neither an adapter's defect nor a server's redirect can turn a fetch into a walk.
Option 3 would remove the bulk paths that PubChem and ChEMBL direct large users to, and option 2 would block them until an answer that may not come.
Option 4 would make provsnap read the very pages a crawler reads.

### Rules

- A host policy may mark a file host as serving named files only.
- `ftp.ncbi.nlm.nih.gov` and `ftp.ebi.ac.uk` carry the mark.
  The policy of `ftp.ncbi.nlm.nih.gov`, with its mark, arrives before the PubChem adapter is built, that is, before M4a, as [ADR 0035](0035-pubchem-fetch-paths.md) requires.
  The policy of `ftp.ebi.ac.uk` arrives with M7, the ChEMBL milestone.
  The network milestone, M2a, ships the mark and its refusals.
- On such a host, provsnap requests only files that the provider publishes by name for bulk download, such as PubChem's SDF chunks and their `.md5` files, `CID-Date.gz`, `bioactivities.tsv.gz`, `RevokedAids.gz`, and a ChEMBL release's files.
- Provsnap never requests a directory listing on such a host, never walks a directory tree, and never follows a link found in a response body.
  The network edge offers no call that lists a directory or follows a link in a body.
- The network edge refuses a request for a directory on such a host:
    - On the first request, it fails with `net.listing_refused`, an internal error, exit 1, because such a request comes from an adapter's code, not from upstream.
    - On a redirect hop, it fails with `net.redirect_refused`, an upstream error, exit 6 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- Whether another file host carries the mark is decided with that host's policy, when its adapter's milestone proposes it.

### Consequences

- Good: the bulk paths of [ADR 0035](0035-pubchem-fetch-paths.md) and [ADR 0057](0057-pubchem-bioactivities.md), and ChEMBL's release archive, read from the hosts that the providers name for bulk use.
- Good: a defect in an adapter, or a redirect from the server, cannot make provsnap read a listing or walk a tree on these hosts.
- Bad: a planner cannot learn file names from a listing, so the suggestion in [ADR 0035](0035-pubchem-fetch-paths.md) that the bulk planner read chunk ranges from the SDF listing is ruled out.
  The planner must compute each name from what it already knows.
- Bad: ChEMBL documents its downloads by the directory `latest/`, so provsnap must name a release's files directly rather than browse that directory.
- Neutral: the reading of `robots.txt` in this record is ours; neither NCBI nor EMBL-EBI has confirmed it.
- Risk: a provider may read its `robots.txt` differently and block clients that fetch any path.
  Refusals such as 403 on named files would appear in the run journal, and we would then ask the provider.

### Confirmation

- Nothing checks these rules yet: `dev` has no `_net/` package.
- The network milestone, M2a, adds the mark and its tests: a host marked for named files only refuses a request for a directory with `net.listing_refused`, and a redirect to a directory with `net.redirect_refused`, in each case before a connection opens.
- The policy of `ftp.ncbi.nlm.nih.gov`, with its mark, arrives before the PubChem adapter is built, that is, before M4a, and that of `ftp.ebi.ac.uk` with M7; the policy tests of each check the mark.
- That no call lists a directory or follows a link in a body is checked in review of each milestone that touches the network edge.

## Pros and Cons of the Options

### Named Files Only, Enforced in the Network Edge

The rules above.

- Good, because the bulk paths stay on the hosts the providers recommend.
- Good, because provsnap never reads a listing, so it never behaves as a crawler on these hosts.
- Good, because a redirect to a listing is refused like a request for one.
- Bad, because the name of every file must be known or computed without a listing.

### Ask the Providers First

Write to NCBI and EMBL-EBI, and fetch nothing from these hosts until they answer.

- Good, because the providers' own reading would replace ours.
- Bad, because the bulk paths would wait on an answer with no date, and the pages of both providers already send bulk users to these hosts.

### Treat `Disallow: /` as Binding

Fetch nothing from either host.

- Good, because it follows the letter of both files.
- Bad, because it removes the bulk compound path, the bulk bioactivity file, and ChEMBL's release archive, which PubChem and ChEMBL point large users to.
- Bad, because RFC 9309 addresses crawlers and says its rules are not access authorization, so the letter of the file does not settle a named download.

### Named Files, and Listings Fetched by Name

Fetch a listing page by its exact address, never recursively, to learn file names such as chunk ranges.

- Good, because the planner could follow NCBI if it changes the chunk layout again, as [ADR 0035](0035-pubchem-fetch-paths.md) suggested.
- Bad, because a listing is the page a crawler reads, and it would carry provsnap across the line that this record draws.
- Bad, because the network edge could no longer refuse every request for a directory, so a defect could go further.

## Open Questions and Further Research

- How does the bulk planner learn the names of the SDF chunks it needs without the listing?
  Today each chunk covers 500,000 compound IDs and is named by its range, so names can be computed, but NCBI changed the chunk size once, in November 2019.
  A README fetched by name, or a check that fails when a computed name is missing, are candidates (research priority: medium).
- Would NCBI and EMBL-EBI confirm that a client fetching named files from their file hosts is outside their `Disallow: /`?
  A written answer would replace our reading (research priority: medium).
- How does the network edge recognize a request for a directory?
  A path that ends in `/` is the candidate, and Apache redirects a directory without the slash to one with it by default.
  A server could still serve a listing at a path without a trailing slash and without a redirect, and the hosts' other servers are unknown (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record rules out the listing that ADR 0035 suggested without editing ADR 0035.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 1 for a defect in provsnap's own request, and exit 6 for a refused hop.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport and the hand-followed redirects through which a hop to a listing is refused.
- [ADR 0033](0033-network-politeness.md): the host policies that carry the mark, and the open question on `robots.txt` that this record settles.
- [ADR 0035](0035-pubchem-fetch-paths.md): the bulk compound path, whose planner may not read the SDF listing.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL release archive, fetched by name from the EMBL-EBI file host.
- [ADR 0057](0057-pubchem-bioactivities.md): the bulk bioactivity file, fetched by name from NCBI's file host.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): the PubChem milestones, M4a and M4b, before the first of which NCBI's file host gets its policy.

## References

1. [RFC 9309: Robots Exclusion Protocol](https://www.rfc-editor.org/rfc/rfc9309.html).
   IETF, September 2022.
   Accessed 2026-11-30.
2. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling).
   PubChem, NCBI, last updated 2026-08-19.
   Accessed 2026-11-28.
3. [Downloads](https://pubchem.ncbi.nlm.nih.gov/docs/downloads).
   PubChem, NCBI, last updated 2026-03-26.
   Accessed 2026-11-28.
4. [Downloads](https://chembl.gitbook.io/chembl-interface-documentation/downloads).
   ChEMBL interface documentation, EMBL-EBI.
   Accessed 2026-11-30.
5. [`robots.txt`](https://ftp.ncbi.nlm.nih.gov/robots.txt) of NCBI's file host.
   NCBI, as served on 2026-11-28.
   Accessed 2026-11-28.
6. [`robots.txt`](https://ftp.ebi.ac.uk/robots.txt) of the EMBL-EBI file host.
   EMBL-EBI, as served on 2026-11-28.
   Accessed 2026-11-28.
7. [`TermsOfUse.txt`](https://ftp.ebi.ac.uk/TermsOfUse.txt).
   EMBL-EBI, last modified 2025-07-17.
   Accessed 2026-11-28.
8. [Apache Module `mod_dir`](https://httpd.apache.org/docs/2.4/mod/mod_dir.html).
   The Apache Software Foundation, Apache HTTP Server 2.4 documentation.
   Accessed 2026-11-30.
9. [GNU Wget 1.25.0 Manual](https://www.gnu.org/software/wget/manual/wget.html).
   Free Software Foundation.
   Accessed 2026-11-30.
10. [Settings](https://docs.scrapy.org/en/latest/topics/settings.html).
    Scrapy developers, Scrapy 2.20.0 documentation.
    Accessed 2026-11-28.
11. [Google's user-triggered fetchers](https://developers.google.com/search/docs/crawling-indexing/google-user-triggered-fetchers).
    Google Search Central.
    Accessed 2026-11-30.
