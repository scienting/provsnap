# ADR 0034: A User-Agent with a Contact Address

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Every request that provsnap sends carries the User-Agent `provsnap/<version> (+https://github.com/scienting/provsnap; hello@scient.ing)`, which names the tool, its repository, and a dedicated Scienting mailbox.
A user can replace the contact address with their own, no personal address is ever sent, and only the transport module sets the header.
We chose this because the providers we depend on share their servers among all clients and block clients that misbehave, and a provider that can identify our traffic and write to a person can warn us before it blocks anyone.

## Context and Problem Statement

Provsnap fetches what it pins from the providers' own servers, and those providers limit how fast a client may send requests.
PubChem's [About page](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/about.md) says its website and programmatic services serve "several million users worldwide" each month, so its limits protect a shared resource.
PubChem's [programmatic access policy](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/programmatic-access.md) asks "that any user, application, or organization not make more than 5 requests per second", and says "We cannot offer API keys or whitelists to exceed these limits".
Its [dynamic throttling page](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/dynamic-request-throttling.md) says that a user who "continuously exceeds the limit" is "blocked for a period of time", and that "If the excessive number of requests does not stop, then the blocking time only grows".

That growing block is the risk new code runs: retry and limiter code could misbehave the first time it meets a provider's throttling and get an address blocked.
A whole lab can share that address on a campus or company network.
We answer the risk in four ways.
Tests run against a local fault server before any live traffic, defaults stay below each published limit ([ADR 0033](0033-network-politeness.md)), the run journal is evidence of what was sent, and a contact address goes in the User-Agent, which this record settles.

[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.txt), Section 10.1.5, defines the header.
It says the User-Agent "is often used by servers to help identify the scope of reported interoperability problems".
It also says "A user agent SHOULD send a User-Agent header field in each request unless specifically configured not to do so".
The value is one or more product identifiers, each a name and an optional version, followed by optional comments in parentheses (Section 5.6.5).
The RFC asks a sender to "limit generated product identifiers to what is necessary to identify the product".
It warns that "Overly long and detailed User-Agent field values increase request latency and the risk of a user being identified against their wishes ('fingerprinting')".

Beyond the RFC's advice, a sender that sets no value of its own still sends one, because the HTTP library supplies a default.
In [its source code](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_client.py), httpx2 sets `USER_AGENT = f"python-httpx2/{__version__}"`, and [httpx](https://raw.githubusercontent.com/encode/httpx/master/httpx/_client.py) and [Requests](https://raw.githubusercontent.com/psf/requests/main/src/requests/utils.py) send `python-httpx/<version>` and `python-requests/<version>` in the same way.
Such a value names a library that many unrelated scripts use, and no one to contact.
Against that default, [ADR 0032](0032-httpx2-behind-one-transport-module.md) has the transport module set each behavior that matters explicitly, and the User-Agent is one of them.

## Decision Drivers

- A provider can tell provsnap's traffic apart from every other client of the same HTTP library.
- A provider that sees a problem can reach a person before it blocks an address.
- No one's personal address is sent unless that person chose to send it.
- A user who runs provsnap at scale can take responsibility for their own traffic.
- The header follows RFC 9110 and the conventions that providers publish.
- The value is short and stable, with no detail that helps fingerprint a user.
- One place in the code sets the header, so one test can check it.

## Prior Art and Market

Providers that serve research data to scripts converge on one request: identify the client, and give an address that a person reads.
They differ in what they offer in return and in whose address they want.
The entries below cover NCBI, Wikimedia, Crossref, and OpenAlex first, then services outside research data, then the client libraries for our sources.

The [E-utilities guide](https://web.archive.org/web/20261024195313id_/https://www.ncbi.nlm.nih.gov/books/NBK25497/) of the National Center for Biotechnology Information (NCBI) asks for two URL parameters rather than a header.
The guide says "The value of tool should be a string with no internal spaces that uniquely identifies the software producing the request".
For the other parameter it says "The value of email should be a complete and valid e-mail address of the software developer and not that of a third-party end user".
NCBI says the address "will be used only to contact developers if NCBI observes requests that violate our policies, and we will attempt such contact prior to blocking access".
The registered pair may name "either a developer or the organization creating the software", and NCBI restores a blocked address only after registration.
The same book's [parameter reference](https://web.archive.org/web/20260902145717id_/https://www.ncbi.nlm.nih.gov/books/NBK25499/) describes `email` as the "E-mail address of the E-utility user", so NCBI's own pages disagree on whose address belongs there.
NCBI's general [website and data usage policies](https://www.ncbi.nlm.nih.gov/home/about/policies/) repeat the request: "Use the URL parameter email, and tool for distributed software, so that we can track your project and contact you if there is a problem".
[Biopython's Entrez module](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html) follows this convention: "The tool parameter will default to Biopython", and the module asks the user to set an email "so the NCBI can contact you if there is a problem".

The [Wikimedia Foundation User-Agent Policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy) has required a User-Agent "for all requests" since February 15, 2010.
It asks a bot to send a header "supplying some way of contacting you, the operator", as "an email address, a website, or a wiki user", and gives the example `CoolBot/0.0 (https://example.org/coolbot/; coolbot@example.org) generic-library/0.0`, which has the same shape as ours.
"User-Agent strings that begin with non-descriptive default values, such as python-requests/x, may also be blocked", and on Wikimedia wikis a missing, empty, or generic value gets "an HTTP 403 error".
The same page says both that the requirement "is not automatically enforced" and that it "may be enforced in specific cases as needed", so the policy alone does not show how it is enforced in practice.

Crossref's [access documentation](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/) offers a "polite" pool to a client that includes an email "in the `mailto` parameter or agent header".
The polite pool allows 10 requests a second for single DOI lookups and 3 for queries, against 5 and 1 for the public pool, and Crossref will "first make an effort to contact you" before a manual block.
Crossref has rate-limited the polite pool by email address since [July 21, 2026](https://community.crossref.org/t/refining-rest-api-limits-for-improved-stability-and-reliability/16137), and it warns that "users who are part of a group using a default email address in requests (such as info@example.com)" will "be rate limited together".

OpenAlex ran a polite pool keyed on `mailto` until early 2026.
Its [page of retired features](https://help.openalex.org/api/deprecations/) now says "This system has been replaced by API keys" and "The `mailto` parameter is ignored".
Its [authentication page](https://help.openalex.org/api/authentication/) ties each key to the verified email of the person who uses it, and limits use without a key per IP address.

Providers outside research data ask for the same identification.
The [EDGAR access page](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data) of the US Securities and Exchange Commission (SEC) asks automated clients to "declare your user agent", with the sample `Sample Company Name AdminContact@<sample company domain>.com`: an organization and an administrative mailbox, not a person.
The OpenStreetMap Foundation's [Nominatim policy](https://operations.osmfoundation.org/policies/nominatim/) requires "a valid HTTP Referer or User-Agent identifying the application", and rejects the stock values that HTTP libraries set, and applies its limits to "the sum of traffic by all your users".
[GitHub's REST API](https://docs.github.com/en/rest/using-the-rest-api/getting-started-with-the-rest-api?apiVersion=2022-11-28) rejects requests with no User-Agent and recommends a username or application name, which "allows GitHub to contact you if there are problems".

[PubChemPy 1.0.5](https://raw.githubusercontent.com/mcs07/PubChemPy/main/pubchempy.py), one of the PubChem clients we read, sets no User-Agent of its own in the code we saved, while the R package [`webchem`](https://raw.githubusercontent.com/ropensci/webchem/master/R/pubchem.R) sends `httr::user_agent(webchem_url())`, which names the package's web page.
We found no User-Agent rule on PubChem's own policy pages.

| Provider or convention | Where the identity goes | Whose contact | What the client gets |
| --- | --- | --- | --- |
| RFC 9110 | `User-Agent`: product tokens and comments | Not specified | Servers can scope problems to a client |
| NCBI E-utilities | `tool` and `email` URL parameters, registered | The developer's, "not that of a third-party end user" (one page); "the E-utility user" (another) | Contact before a block; registration lifts a block |
| Wikimedia | `User-Agent` with contact in the comment | The operator's | Not being blocked; 403 for generic values |
| Crossref | `mailto` parameter or `User-Agent` | The user's; limits counted per address since July 2026 | Higher limits; contact before a manual block |
| OpenAlex | API key; `mailto` ignored since 2026 | The key owner's verified email | A larger daily budget |
| SEC EDGAR | `User-Agent` | An organization's admin mailbox | Not being blocked |
| Nominatim | `User-Agent` or `Referer` | The application's | Not being blocked; limits summed over all users |
| provsnap | `User-Agent`: product token, repository URL, mailbox | Scienting's dedicated mailbox by default; the user's own when configured | A route for contact before a block, if the provider uses it |

The table shows two conventions that pull in different directions.
NCBI's guide and the SEC sample want the developer's or the organization's address, which is what our default sends.
Crossref's per-address limits and OpenAlex's per-user keys treat the address as the identity of the person running the client, which is what a user's own replacement sends.

The providers' operations teams care first, because they decide whether to block.
Researchers and companies running provsnap care because a block on a shared address stops a whole lab or pipeline, and companies with rules about outbound data care which address leaves their network.

## Considered Options

1. A fixed User-Agent that names provsnap, our repository, and a dedicated Scienting mailbox, which a user can replace with their own contact (chosen).
2. The HTTP library's default User-Agent.
3. Our repository URL alone, with no mailbox.
4. A personal address of one of us.
5. No default contact: every user must configure their own address before provsnap sends a request.

## Decision Outcome

We chose option 1.
It is the only option that meets the first three drivers for every user from the first request: the product token identifies provsnap, the mailbox reaches a person, and no one's personal address is sent.
It follows the form of RFC 9110, with the product identifier holding only a name and a version and the contact in a comment, and it matches the shape that Wikimedia's policy gives as its example.
The dedicated mailbox keeps personal addresses out of the header, and the replacement lets a user who runs provsnap at scale take the provider's messages directly.
Provsnap does not enforce the replacement: a user who sets no address keeps sending `hello@scient.ing`.

### Rules

- Every request that provsnap sends carries this User-Agent, where `<version>` is the installed version of provsnap:

    ```text
    provsnap/<version> (+https://github.com/scienting/provsnap; hello@scient.ing)
    ```

- `hello@scient.ing` is a dedicated Scienting mailbox, approved for this use.
- A user can replace the contact address with their own, through configuration or an environment variable.
  Users of the released tool replace it with their own contact.
- No personal address is ever sent.
- Only the transport module sets the header.

### Consequences

- Good: a provider that sees unusual traffic can tell that it comes from provsnap, find our project, and write to a person.
- Good: the header carries no Python, library, or platform version, which keeps it short and follows the advice of RFC 9110 against fingerprinting detail.
- Bad: a provider's message about the traffic of a user who keeps the default goes to Scienting, not to that user.
- Bad: this record does not fix the names of the configuration setting and of the environment variable.
- Risk: a provider that counts limits per contact address, as Crossref has done [since July 2026](https://community.crossref.org/t/refining-rest-api-limits-for-improved-stability-and-reliability/16137), would put every user who keeps the default into one shared budget.
  PubChem's published policies do not count that way.
  We have not read the policies of the RCSB (the Research Collaboratory for Structural Bioinformatics) or EMBL-EBI (the European Bioinformatics Institute of the European Molecular Biology Laboratory) on this point.
  We would notice such counting as throttling that does not match one user's own request rate.
- Risk: the mailbox goes unread, and a provider's warning is missed.
  We would notice only when a block happens, so the mailbox needs an owner.

### Confirmation

Nothing checks this rule yet.
Tests written with the transport module will assert the exact header on every request that the local fault server receives, including each redirect hop that the module follows, and will assert that a replacement changes only the contact.
Only `src/provsnap/_net/transport.py` imports httpx2 ([ADR 0032](0032-httpx2-behind-one-transport-module.md)), and a guard could also search the source tree for `User-Agent` and fail if it appears anywhere else.

## Pros and Cons of the Options

### A Fixed User-Agent with a Dedicated Mailbox, Replaceable by the User

The header names provsnap and its version, our repository, and `hello@scient.ing`, and a user may replace it with their own address.

- Good, because every request identifies the tool and a person to write to, with no setup by the user.
- Good, because it has the form RFC 9110 defines and the shape Wikimedia's policy shows.
- Good, because the address belongs to an organization, as in the SEC's sample and NCBI's registration rule.
- Bad, because messages about a user's traffic reach us rather than that user, unless the user sets their own address.
- Neutral, because the version in the product token tells a provider which release misbehaved, at the cost of one more detail in the header.

### The HTTP Library's Default User-Agent

We would send `python-httpx2/<version>`, which the library sets when told nothing.

- Good, because it needs no code and no configuration.
- Bad, because it names neither provsnap nor anyone to contact.
- Bad, because Wikimedia and Nominatim say they may block or refuse stock library values, so it invites the outcome this record tries to avoid.
- Bad, because it breaks the rule of [ADR 0032](0032-httpx2-behind-one-transport-module.md) that the transport module sets every behavior explicitly.

### Our Repository Address Alone, Without a Mailbox

The header would name provsnap and link the repository, with no email.

- Good, because it identifies the tool and sends no address at all.
- Bad, because it gives a provider no address to write to; a provider would have to open an issue in a public tracker to reach us.
- Bad, because Crossref's polite pool and NCBI's contact-before-block practice both rest on an email address.

### A Personal Address of One of Us

The header would carry the address of a person on our team.

- Good, because a provider would reach someone directly.
- Bad, because every request from every user would send that person's address to every provider.
- Bad, because the address stops working when that person's role changes.

### No Default Contact

Provsnap would refuse to send a request until the user configured an address.

- Good, because the provider would always reach the person whose traffic it sees, which suits per-address limits such as Crossref's.
- Good, because it matches NCBI's parameter reference, which calls the address that of "the E-utility user".
- Bad, because a first run would fail before any data is fetched, which most users of a command-line tool do not expect.
- Bad, because users would invent placeholder addresses to get past the check, which Crossref says can lead to blocking ("Repeated use of invalid email addresses could lead to your API access being blocked").
- Bad, because it contradicts NCBI's guide, which asks for the developer's address "and not that of a third-party end user".

## Open Questions and Further Research

- Should the released tool keep sending our mailbox by default, or warn a user who runs large jobs without their own address?
  NCBI's two pages and Crossref's per-address limits disagree on whose address providers want, and the answer decides who hears about a problem first.
  We would find out by asking PubChem, EMBL-EBI, and RCSB how they prefer to be identified, and by reading how they have contacted other tools' developers.
  (research priority: medium)
- Do our providers read the User-Agent comment and write to the address before blocking?
  We rely on that reading, and we have no evidence either way for PubChem, RCSB, or ChEMBL.
  A short written question to each provider's help desk would settle it.
  (research priority: medium)
- What are the names of the configuration setting and the environment variable that replace the contact, and does the replacement also allow replacing the repository URL for a fork?
  A later record or the configuration specification sets them.
  (research priority: low)
- Should the header also name the HTTP library, as Wikimedia's generic format suggests (`<client name>/<version> (<contact information>) <library/framework name>/<version>`)?
  The library name would help a provider diagnose a library bug, against the advice of RFC 9110 to limit detail.
  (research priority: low)
- How should the documentation warn a user that a personal address they configure is sent to every host provsnap contacts?
  The choice belongs to the user, who should make it knowingly.
  (research priority: low)
- How does an API key or a registered `tool` and `email` pair sit beside the User-Agent in the transport module, if a future source requires one, as OpenAlex and NCBI's E-utilities do?
  No 0.1 source requires such a credential.
  (research priority: low)

## Related Decisions

- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport module that alone sets the header.
- [ADR 0033](0033-network-politeness.md): the rate limits and backoff that keep traffic below each provider's published limit.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem fetch paths, whose host blocks clients that keep exceeding its limits.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL adapter, which downloads release archives from EMBL-EBI.

## References

1. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/programmatic-access.md).
   PubChem, NCBI, last updated May 19, 2025.
   Accessed 2026-11-28.
2. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/dynamic-request-throttling.md).
   PubChem, NCBI, last updated August 19, 2026.
   Accessed 2026-11-28.
3. [About PubChem](https://pubchem.ncbi.nlm.nih.gov/pcfe/docs/markdown/about.md).
   PubChem, NCBI, last updated May 14, 2026.
   Accessed 2026-11-28.
4. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.txt).
   R.
   Fielding, M.
   Nottingham, J.
   Reschke (eds.), IETF, June 2022.
   Accessed 2026-11-28.
5. [httpx2 `_client.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_client.py).
   Pydantic, main branch, commit of 2026-11-07.
   Accessed 2026-11-28.
6. [httpx `_client.py`](https://raw.githubusercontent.com/encode/httpx/master/httpx/_client.py).
   Encode OSS, master branch, version 0.29.0.
   Accessed 2026-11-28.
7. [Requests `utils.py`](https://raw.githubusercontent.com/psf/requests/main/src/requests/utils.py).
   Python Software Foundation, main branch, version 2.34.2.
   Accessed 2026-11-28.
8. [A General Introduction to the E-utilities](https://web.archive.org/web/20261024195313id_/https://www.ncbi.nlm.nih.gov/books/NBK25497/).
   Eric Sayers, NCBI Bookshelf, last updated November 17, 2022 (Wayback Machine capture of 2026-10-24).
   Accessed 2026-11-28.
9. [The E-utilities In-Depth: Parameters, Syntax and More](https://web.archive.org/web/20260902145717id_/https://www.ncbi.nlm.nih.gov/books/NBK25499/).
   Eric Sayers, NCBI Bookshelf, last updated March 4, 2026 (Wayback Machine capture of 2026-09-02).
   Accessed 2026-11-28.
10. [Website and Data Usage Policies](https://www.ncbi.nlm.nih.gov/home/about/policies/).
    NCBI, undated.
    Accessed 2026-11-28.
11. [Accessing NCBI's Entrez Databases](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html).
    The Biopython Contributors, Biopython 1.88 documentation.
    Accessed 2026-11-28.
12. [Policy: Wikimedia Foundation User-Agent Policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy).
    Wikimedia Foundation, revision of 2026-03-27.
    Accessed 2026-11-28.
13. [Access and Authentication](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/).
    Crossref, last updated October 16, 2025.
    Accessed 2026-11-28.
14. [Crossref Community: Refining REST API Limits for Improved Stability and Reliability](https://community.crossref.org/t/refining-rest-api-limits-for-improved-stability-and-reliability/16137).
    Crossref Community Forum, July 21, 2026.
    Accessed 2026-11-28.
15. [Deprecations](https://help.openalex.org/api/deprecations/).
    OpenAlex, last updated November 24, 2026.
    Accessed 2026-11-28.
16. [Authentication](https://help.openalex.org/api/authentication/).
    OpenAlex, last updated November 23, 2026.
    Accessed 2026-11-28.
17. [Accessing EDGAR Data](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data).
    US Securities and Exchange Commission, last reviewed November 20, 2026.
    Accessed 2026-11-28.
18. [Nominatim Usage Policy](https://operations.osmfoundation.org/policies/nominatim/).
    OpenStreetMap Foundation, Operations Working Group, undated.
    Accessed 2026-11-28.
19. [Getting Started with the REST API](https://docs.github.com/en/rest/using-the-rest-api/getting-started-with-the-rest-api?apiVersion=2022-11-28).
    GitHub Docs, API version 2022-11-28.
    Accessed 2026-11-28.
20. [PubChemPy `pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/main/pubchempy.py).
    Matt Swain, version 1.0.5, September 8, 2025.
    Accessed 2026-11-28.
21. [webchem `R/pubchem.R`](https://raw.githubusercontent.com/ropensci/webchem/master/R/pubchem.R).
    rOpenSci, version 2.0.0.
    Accessed 2026-11-28.
