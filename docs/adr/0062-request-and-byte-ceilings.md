# ADR 0062: Request and Byte Ceilings for Every Plan, with Every Request Sent Counted

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

Every plan, whether made from a recipe or from a lock, is bounded by a request ceiling for each host and a ceiling on the total bytes it downloads, and flags raise them.
The PubChem ceiling of [ADR 0035](0035-pubchem-fetch-paths.md), 10,000 requests per host per run, becomes one instance.
The planner refuses a plan above a ceiling before the planned requests are sent, after only the reads that planning needs, exit 2.
At run time, every request sent counts toward its host's ceiling, retries and redirect hops included, every hop passes the rate limiter, and the request that would pass the ceiling is not sent and fails with `net.ceiling_exceeded`, an upstream error, exit 6.
We extend the ceiling to every source because a discovery by date window on the RCSB PDB, or a ChEMBL release download, can flood a host or a disk as a large PubChem selection can.
We count every request sent because hops and retries that upstream causes would otherwise carry a run past its bound unseen.

## Context and Problem Statement

[ADR 0035](0035-pubchem-fetch-paths.md) gave provsnap one ceiling: by default the planner refuses a plan above 10,000 requests per host per run, a refusal for PubChem's compounds names the bulk files instead, and a flag raises the ceiling.
It rests on PubChem's own requests.
PubChem asks "that any user, application, or organization not make more than 5 requests per second", and asks users with a large dataset to contact it ([PubChem, programmatic access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access)).
Its throttling page warns that a user who sends "too many requests" will "get blocked for a period of time" ([PubChem, dynamic request throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling)).

That ceiling covers one source, counts planned requests only, and bounds no bytes.
Other sources can be as large:

- The RCSB PDB says that "access to static files is not restricted" ([RCSB PDB, Web APIs overview](https://www.rcsb.org/docs/programmatic-access/web-apis-overview)), so a selection by date window alone could plan a download of most of the archive.
- One ChEMBL release archive, `chembl_37_sqlite.tar.gz`, measured 5,764,252,857 bytes in our probe of 2026-11-28, and a selection that names ChEMBL downloads it whole ([ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md)).
- A lock, not only a recipe, drives a plan: rebuilding a lock fetches what the lock names, so a lock from someone else can ask for as much as a recipe can.

A plan also cannot count every request in advance.
Provsnap follows redirects by hand, with a cap on hops ([ADR 0032](0032-httpx2-behind-one-transport-module.md)), and retries a failed request up to five attempts through the rate limiter ([ADR 0033](0033-network-politeness.md)).
Each hop and each retry is a request that the provider receives, and a redirect loop or a long chain of redirects would multiply the requests of a plan.
RFC 9110 says that a client "SHOULD detect and intervene" in cyclical redirects ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html)).
[ADR 0031](0031-adapter-protocol-and-plugin-loading.md) notes a further gap: some plans depend on data that only a fetch reveals, such as the compounds that a PubChem heading's annotations link, so a ceiling checked only at planning would act late.

[ADR 0013](0013-exit-codes-and-error-model.md) gives a refused plan exit 2, a usage error, and an upstream or network failure exit 6.

So the question this record answers is how provsnap bounds the requests and the bytes of a run for every source, and what happens when a run reaches a bound.

## Decision Drivers

- No run sends more requests to a host, or downloads more bytes, than a stated bound, unless the user raises the bound.
- A plan that is too large is refused before its planned requests reach a provider, after only the reads that planning needs.
- The bound counts what the provider receives, so redirect hops and retries cannot carry a run past it unseen.
- One rule serves every source and every adapter, built-in or plugin, and every plan, from a recipe or from a lock.
- The exit code tells a script whether its own plan was too large or upstream carried the run past the bound.

## Prior Art and Market

Crawlers and download tools bound a run in several ways, and the redirect caps we read apply to one resource or transfer, not to a run as a whole.

- **Scrapy:** The `CloseSpider` extension closes a spider when it passes `CLOSESPIDER_PAGECOUNT`, "the maximum number of responses to crawl", or `CLOSESPIDER_ERRORCOUNT`, "the maximum number of errors to receive before closing the spider"; both default to 0, which turns them off ([Scrapy, extensions](https://docs.scrapy.org/en/latest/topics/extensions.html)).
  Separately, `DOWNLOAD_MAXSIZE` aborts any one response above 1 GiB ([Scrapy, settings](https://docs.scrapy.org/en/latest/topics/settings.html)).
- **GNU Wget 1.25.0:** `--quota` sets a download quota for automatic retrievals, and "quota will never affect downloading a single file".
  `--max-redirect` allows 20 redirects per resource by default, "which is usually far more than necessary" ([GNU Wget manual](https://www.gnu.org/software/wget/manual/wget.html)).
- **The `curl` tool, 8.23.1:** `--max-redirs` caps redirects at 50 by default ([`curl` man page](https://curl.se/docs/manpage.html)).
- **The Fetch standard:** A browser's fetch returns a network error when a request's redirect count reaches 20 ([WHATWG Fetch](https://fetch.spec.whatwg.org/)).
- **PubChem:** The provider itself bounds clients by throttling and blocking, and points large users to its bulk files ([PubChem, dynamic request throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling)).

| Tool | Requests in a run | Bytes | Redirects |
| --- | --- | --- | --- |
| Scrapy | `CLOSESPIDER_PAGECOUNT`, responses, off by default | 1 GiB per response | Not covered by the pages we read |
| GNU Wget 1.25.0 | No count | `--quota`, for recursive retrievals only | 20 per resource |
| `curl` 8.23.1 | No count | Not covered by the pages we read | 50 per transfer |
| Provsnap | A ceiling per host, checked at planning and on every request sent | A ceiling on the plan's total bytes | 5 per request ([ADR 0064](0064-politeness-numbers.md)), each one counted toward the ceiling |

Provsnap's ceiling is closest to the page count of Scrapy, with two differences.
It is on by default, and it counts requests sent, not responses, so that each hop and each retry counts too.
The people who care are the providers, whose hosts a large plan would load, and users, whose disks and time a mistaken selection would fill.
A user learns from the refusal to raise a flag or to use a bulk path.

## Considered Options

1. Request and byte ceilings for every plan, refused at planning with exit 2, with every request sent counted at run time and the request past a ceiling failing as an upstream error, exit 6 (chosen).
2. The PubChem ceiling alone, as [ADR 0035](0035-pubchem-fetch-paths.md) had it.
3. The run-time refusal as a usage error, exit 2.
4. A run-time count that only counts and never refuses.
5. The run-time refusal under an approved code, without a code of its own.

Options 2 to 5 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
The ceilings reach every source and every plan, so a window on the RCSB PDB, a ChEMBL archive, and a rebuilt lock are bounded as a PubChem selection is.
A plan that is too large is refused before the planned requests are sent, after only the reads that planning needs ([ADR 0035](0035-pubchem-fetch-paths.md)), with the usage code of a refused plan.
At run time, the count takes in every request sent, including hops and retries, so the ceiling bounds what the provider receives.
It also covers the requests that a plan could not count in advance.
The request past the ceiling fails as an upstream error, because the plan was within its bound and the redirects or failures of upstream carried the run past it.
Its own code, `net.ceiling_exceeded`, lets a script tell that case from a failing host.

### Rules

- Every plan, from a recipe or from a lock, is bounded by a request ceiling for each host and by a ceiling on the total bytes it downloads.
  Flags raise the ceilings.
- PubChem's default of 10,000 requests per host per run ([ADR 0035](0035-pubchem-fetch-paths.md)) is one instance.
  The defaults for the other hosts, and the default byte ceiling, are set with each adapter's milestone: M3b for the RCSB PDB, the PubChem milestones for PubChem ([ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md)), and M7 for ChEMBL.
- The planner refuses a plan whose requests or bytes exceed a ceiling before the planned requests are sent, after only the reads that planning needs ([ADR 0035](0035-pubchem-fetch-paths.md)), as a refused plan, exit 2 ([ADR 0013](0013-exit-codes-and-error-model.md)).
  A refusal for PubChem's compounds names the bulk files ([ADR 0035](0035-pubchem-fetch-paths.md)).
- At run time, every request sent to a host counts toward that host's ceiling: first attempts, retries, redirect hops, and range requests alike.
- Every redirect hop passes the rate limiter, as every retry does ([ADR 0033](0033-network-politeness.md)).
- The request that would pass the ceiling is not sent.
  It fails with `net.ceiling_exceeded`, an upstream error, exit 6.
- The network milestone, M2a, builds the count and the refusal; the engine, M3a, sets each ceiling and builds the planner's refusal.

### Consequences

- Good: a selection by window on the RCSB PDB, a ChEMBL download, and a lock received from someone else are bounded like a PubChem selection.
- Good: a redirect loop ends at the hop cap, and a long chain or a storm of retries ends at the ceiling, so neither can multiply the requests of a plan without limit.
- Good: the exit code separates a plan that was too large, exit 2, from a run that upstream carried past its bound, exit 6.
- Good: the run-time count bounds the requests that a plan cannot count in advance, such as the compounds a PubChem heading's annotations link ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- Bad: a plan within its ceiling can still fail late, after much of its work, when hops and retries push it past the ceiling; the user must then raise the flag and run again.
- Bad: large studies need the flag more often, now that every source has a ceiling.
- Neutral: a ceiling bounds one run; nothing bounds a user who starts many runs, which the host lock makes share one rate at each host but does not count ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
- Risk: a default set too low would refuse ordinary selections, and one set too high would let a mistaken one through.
  Refusals in ordinary use, and runs that end in `net.ceiling_exceeded`, are how we would notice; each adapter's milestone sets its defaults from the request counts of real selections.

### Confirmation

- Nothing checks these rules yet: `dev` has no `_net/` package and no planner.
- The network milestone, M2a, adds the count and its tests.
  A fault-server test expects a redirect loop to stop at the hop cap, with every hop in provsnap's events and in the server's arrival log within the rate limit.
  Another sets a ceiling of N and expects the server to log exactly N requests, with `net.ceiling_exceeded` for the next one.
- A run of the same tests with a hop that skips the limiter and the count, and one with a count that never refuses, must fail them; the review of the milestone shows both runs.
- The engine milestone, M3a, adds the planner's refusal, with a test that the fixture adapter's plan above the ceiling is refused with exit 2, both from a recipe and from a lock.

## Pros and Cons of the Options

### Ceilings for Every Plan, with Every Request Sent Counted

The rules above.

- Good, because every source and every plan is bounded, in requests and in bytes.
- Good, because the bound counts what the provider receives.
- Good, because the exit code says whose input carried the run past the bound.
- Bad, because a run can fail late, after work that the user must repeat with the flag raised.

### The PubChem Ceiling Alone

Keep the ceiling of [ADR 0035](0035-pubchem-fetch-paths.md) for PubChem only, at planning only.

- Good, because nothing changes.
- Bad, because the RCSB PDB's static files are not rate limited by the provider, and a window-only selection could plan most of the archive with no bound.
- Bad, because hops and retries would not count, so a redirect loop could multiply a plan's requests.

### The Run-Time Refusal as a Usage Error

The request past the ceiling fails with exit 2, like a refused plan.

- Good, because every ceiling failure would share one exit code.
- Bad, because the plan was within its bound, and the requests that carried it past came from the redirects and failures of upstream, which [ADR 0013](0013-exit-codes-and-error-model.md) reports as exit 6.

### A Count That Never Refuses

Count every request at run time and record the total, without refusing.

- Good, because no run would fail late.
- Bad, because the ceiling would bind only planned requests, and a redirect loop or a retry storm could still exceed it without limit.

### An Approved Code Instead of Its Own

Fail the request past the ceiling with a code already approved for the network edge.

- Good, because the list of codes would not grow.
- Bad, because a script reading the code could not tell a ceiling from a failing host or a redirect loop.

## Open Questions and Further Research

- What are the default request ceilings for the RCSB PDB's and ChEMBL's hosts, and the default byte ceiling?
  Each adapter's milestone measures the requests and bytes of realistic selections and sets its defaults from them (research priority: medium).
- How does the byte ceiling apply at run time?
  Some hosts send no length, as the RCSB ModelServer did in our probes, and a file can be larger than declared; whether the run-time count also counts bytes is not yet decided (research priority: medium).
- Do the hosts of one limit group, such as the RCSB PDB's Search and Data APIs, share one ceiling, or does each host have its own?
  This record counts per host, as the PubChem ceiling does, while the rate is kept per limit group ([ADR 0033](0033-network-politeness.md)) (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record extends the ceiling of ADR 0035 without editing it.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 2 for a refused plan, and exit 6 for the request past a ceiling.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the planning step, whose late counts the run-time ceiling covers.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): redirects followed by hand, so that each hop can be counted.
- [ADR 0033](0033-network-politeness.md): the rate limiter that every hop and retry passes.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem ceiling of 10,000 requests per host per run, now one instance of this rule.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL release archive, which the byte ceiling bounds.
- [ADR 0057](0057-pubchem-bioactivities.md): the per-assay path, whose plans the PubChem ceiling bounds.
- [ADR 0064](0064-politeness-numbers.md): the cap of 5 hops for one request.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): the PubChem milestones, which set PubChem's byte ceiling.

## References

1. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access).
   PubChem, NCBI, last updated 2025-05-19.
   Accessed 2026-11-28.
2. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling).
   PubChem, NCBI, last updated 2026-08-19.
   Accessed 2026-11-28.
3. [Web APIs Overview](https://www.rcsb.org/docs/programmatic-access/web-apis-overview).
   RCSB Protein Data Bank, last updated 2026-04-10.
   Accessed 2026-11-28.
4. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.html), section 15.4.
   IETF, June 2022.
   Accessed 2026-11-30.
5. [Extensions](https://docs.scrapy.org/en/latest/topics/extensions.html).
   Scrapy developers, Scrapy 2.20.0 documentation.
   Accessed 2026-11-30.
6. [Settings](https://docs.scrapy.org/en/latest/topics/settings.html).
   Scrapy developers, Scrapy 2.20.0 documentation.
   Accessed 2026-11-30.
7. [GNU Wget 1.25.0 Manual](https://www.gnu.org/software/wget/manual/wget.html).
   Free Software Foundation.
   Accessed 2026-11-30.
8. [`curl` man page](https://curl.se/docs/manpage.html).
   The `curl` project, `curl` 8.23.1.
   Accessed 2026-11-30.
9. [Fetch Standard](https://fetch.spec.whatwg.org/), "HTTP-redirect fetch".
   WHATWG, living standard.
   Accessed 2026-11-30.
