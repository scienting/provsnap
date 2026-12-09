# ADR 0033: Network Politeness, with Limits Shared Across Processes

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap limits its request rate per host with the Generic Cell Rate Algorithm (GCRA) at zero burst tolerance, caps concurrency separately, and sets every default below the provider's published limit, with PubChem at 4 requests a second against its stated 5.
It treats PubChem's 503 and its `X-Throttling-Control` header as throttling signals and ends a run through a per-host circuit breaker.
It also retries only a fixed set of failures with full jitter, and allows only one process at a time to talk to a rate-limited host from a given store.
We chose this design for three reasons.
The token bucket of our first design admits bursts above the limit, and a limit held in one process cannot see a second process.
PubChem counts every request from "any user, application, or organization" against one limit and blocks a client that keeps exceeding it.

## Context and Problem Statement

Provsnap fetches from public services run by the RCSB Protein Data Bank (RCSB PDB), the National Center for Biotechnology Information (NCBI), and the European Molecular Biology Laboratory's European Bioinformatics Institute (EMBL-EBI), under a User-Agent that names us ([ADR 0034](0034-user-agent-with-a-contact-address.md)).
A run can plan many thousands of requests, up to the planner's default ceiling of 10,000 requests per host.
A provider that blocks an address blocks every user behind it, and a provider that identifies the tool by its User-Agent could block every user of it.
Our first design answered that risk with a per-host token bucket, a concurrency cap, and a hook for server feedback, and with the run journal as evidence.
That design fell short of the providers' own statements.

The providers state their limits as follows:

- PubChem's [programmatic access page](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access) asks "that any user, application, or organization not make more than 5 requests per second", and adds: "We cannot offer API keys or whitelists to exceed these limits."
- PubChem's [dynamic request throttling page](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling) says that "Requests exceeding limits are rejected (HTTP 503 error)" and that a user who continuously exceeds the limit is blocked for a period of time.
  It adds that if the requests do not stop, "the blocking time only grows".
  The [programmatic access page](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access) adds that the 503 response may be an HTML document.
- The same throttling page describes the `X-Throttling-Control` header: two indicators of the client's own usage (Request Count and Request Time) and one of the service's concurrent load (Service status), each Green, Yellow, Red, or Black.
  It asks clients to "moderate the speed requests are sent to according to the worst-case usage feedback received".
- The [NCBI website and data usage policies](https://www.ncbi.nlm.nih.gov/home/about/policies/), which PubChem's throttling page links as its usage policies, say "Make no more than 3 requests every 1 second".
  They also ask for runs of more than 100 requests on weekends or between 9 pm and 5 am Eastern Time.
  The guideline is written around E-utilities, for which an [NCBI Insights post of 2017](https://ncbiinsights.ncbi.nlm.nih.gov/2017/11/02/new-api-keys-for-the-e-utilities/) set 3 requests a second per IP address without a key, and 10 a second per key with one.
- The RCSB PDB's [Web APIs overview](https://www.rcsb.org/docs/programmatic-access/web-apis-overview) states that "While access to static files is not restricted, all RCSB PDB APIs have rate limits in place" and that an excess gets HTTP 429.
  It adds that users behind shared university or VPN addresses may reach the limit earlier.
  An [RCSB announcement of 2025-09-04](https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA) set "500 requests per 10 seconds in Search and Data APIs".
- The [EMBL-EBI terms of use](https://www.ebi.ac.uk/about/terms-of-use/), which cover ChEMBL, give no number and say that use that prevents EMBL-EBI from serving others "will result in the user being blocked".

Our own prototypes and probes, not an outside source, gave these results:

- A token bucket at 5 requests a second with a capacity of 5 admits 9 request starts in one half-open second after an idle period.
- A client spaced at exactly 5 a second, with 60 milliseconds of network jitter either way, puts 6 arrivals within a single one-second window at the server.
  At 4 a second, the worst case in 200 seeded trials was 5.
- API responses from the RCSB PDB and PubChem carry no ETag, and file hosts differ in how they answer a ranged request.

These statements and measurements have four consequences for a client:

- Retrying a 503 with ordinary backoff is how a client gets blocked.
- PubChem reports its load per server instance, in the `X-Throttling-Control` header, and asks clients to follow the worst feedback they receive.
- The limit PubChem states applies to "any user, application, or organization", and a limiter inside one process cannot see a second process.
  Together, several processes on one machine, each within its own limit, would exceed it.
- Without a circuit breaker, a long run against a failing host would retry every remaining request.

## Decision Drivers

- No half-open one-second window at the server holds more than the provider's limit, after any idle period and with network jitter.
- Every default stays below the published limit, never at it.
- A provider's own throttling signal is obeyed, not retried through.
- The limit is shared by every process that could count against one user, application, or organization.
- A failing host ends the run, rather than absorbing every remaining request.
- Evidence of politeness comes from an independent witness, not only from provsnap's own journal.
- The limiter is small enough to share safely across event loops and threads, and needs no new dependency.

## Prior Art and Market

Our first design used a [token bucket](https://en.wikipedia.org/wiki/Token_bucket), which holds "at the most b tokens" and lets a conforming flow burst by an amount "determined by the depth of the bucket".
That burst is what our measurement found: a full bucket after an idle period allows a second of requests through at once, on top of the refill.
The alternative, the [Generic Cell Rate Algorithm](https://en.wikipedia.org/wiki/Generic_cell_rate_algorithm), or GCRA, comes from Asynchronous Transfer Mode networks and is described in ITU-T recommendation [I.371, "Traffic control and congestion control in B-ISDN"](https://www.itu.int/rec/T-REC-I.371).
Its virtual scheduling form, in the Wikipedia article's account, keeps one value, the Theoretical Arrival Time (TAT), and admits a cell "if the actual arrival time is after its theoretical arrive time minus the limit value (ta > TAT – τ)".
Unlike a token bucket implementation, it "does not simulate the process of updating the bucket", so there is no processor load when the connection is quiet.
Brandur Leach's [account of GCRA for API rate limiting](https://brandur.org/rate-limiting) describes the same single stored time and contrasts it with leaky buckets that need a background "drip" process.
The algorithm admits no burst at all when the limit value τ is zero: consecutive starts are at least one emission interval apart, so a half-open one-second window holds at most the stated rate.

The limiter fixes the rate; retries and server feedback start from the HTTP standards.
[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html) defines `Retry-After` as "either an HTTP-date or a number of seconds" and says that 503 indicates "a temporary overload or scheduled maintenance".
It also states that "A client SHOULD NOT automatically retry a request with a non-idempotent method unless it has some means to know that the request semantics are actually idempotent".
That rule is our basis for retrying POST requests that only read.
[RFC 6585](https://www.rfc-editor.org/rfc/rfc6585.html) defines 429 Too Many Requests, which "MAY include a Retry-After header".
For backoff, Marc Brooker's [Exponential Backoff and Jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/) defines "Full Jitter" as `sleep = random_between(0, min(cap, base * 2 ** attempt))` and finds that no-jitter backoff "is the clear loser".
For failure handling, Martin Fowler's [CircuitBreaker](https://martinfowler.com/bliki/CircuitBreaker.html) describes a wrapper that, once failures reach a threshold, makes "all further calls to the circuit breaker return with an error, without the protected call being made at all".
Our breaker has no half-open state: it ends the run, because a run is a batch job, not a long-lived service.

Crawlers follow a separate standard: [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html) is written for "automatic clients known as crawlers", which "recursively traverse links", and says that its rules "are not a form of access authorization".
[Scrapy](https://docs.scrapy.org/en/latest/topics/settings.html), a crawler framework, generates projects that obey `robots.txt`, wait 1 second between requests to one domain, with jitter of ±50%, and allow one concurrent request per domain.
Its [AutoThrottle extension](https://docs.scrapy.org/en/latest/topics/autothrottle.html) adapts the delay to latency and slows down on errors.
Provsnap fetches named files and API records planned from a recipe; it does not follow links.
How `robots.txt` applies to the file hosts is one of the open host-policy choices below.

The table compares clients that the RCSB PDB and ChEMBL publish, and Biopython's client for NCBI's E-utilities, with a generated Scrapy project and with provsnap.

| Client | Rate | Retries and backoff | Concurrency | Shared across processes |
| --- | --- | --- | --- | --- |
| [Biopython `Bio.Entrez`](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html) | At most 3 queries a second, 10 with an API key, "automatically enforced by Biopython"; the off-hours rule is "up to you to obey" | Not stated in the tutorial | Not stated | Not stated |
| [RCSB `rcsb-api` 1.7.3](https://rcsbapi.readthedocs.io/en/latest/config/custom_configuration.html) | Search 10 a second, Data 20 a second, as defaults | 5 retries, starting at 1 second and doubling | 4 concurrent Data requests | Not stated |
| [ChEMBL web resource client](https://raw.githubusercontent.com/chembl/chembl_webresource_client/master/chembl_webresource_client/settings.py) | `RESPECT_RATE_LIMIT = True`, with no rate in the settings file | `TOTAL_RETRIES = 3`, `BACKOFF_FACTOR = 2` | `CONCURRENT_SIZE = 50` | Not stated; responses are cached for a day |
| Scrapy, generated project | `DOWNLOAD_DELAY = 1` with jitter, or AutoThrottle | Not covered by the pages we read | 1 per domain | Not stated |
| provsnap | GCRA, zero burst, below each published limit; PubChem at 4 a second | Five attempts, full jitter, `Retry-After` up to a cap; a PubChem 503 pauses the host | `CapacityLimiter` per host | One process per rate-limited host and store, through a file lock |

The settings shown are defaults, not provider policy, and the RCSB PDB documentation warns that raising them "may exceed our API server rate limits, ", which results in HTTP 429 responses.

Beyond the clients, we compared three limiter libraries.
The first, [`aiolimiter`](https://aiolimiter.readthedocs.io/en/stable/), is "a rate limiter for asyncio" implementing a leaky bucket, with instances per event loop, and "The maximum burst size is equal to the `AsyncLimiter.max_rate` value".
The second, [limits](https://limits.readthedocs.io/en/stable/), offers [fixed window, moving window, and sliding window counter strategies](https://limits.readthedocs.io/en/stable/strategies.html), notes that a fixed window allows bursts at window boundaries, and stores counters in memory, Redis, Memcached, or MongoDB, with [async variants](https://limits.readthedocs.io/en/stable/async.html).
The third, [PyrateLimiter](https://raw.githubusercontent.com/vutran1710/PyrateLimiter/v4.6.0/README.md), at `v4.6.0`, defaults to a sliding window log, offers `GCRA` and `TokenBucket` algorithms, and has an SQLite bucket that coordinates "one host, many processes" through a file lock.
Concurrency is a separate limit, and we cap it with anyio's [`CapacityLimiter`](https://anyio.readthedocs.io/en/stable/synchronization.html), whose total tokens can be changed at run time.

Cross-process coordination on one machine can rest on file locks: Python's [`fcntl` module](https://docs.python.org/3/library/fcntl.html) wraps `flock(2)` and the `fcntl()` locking calls on UNIX, which covers Linux and macOS ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
The [`py-filelock` design notes](https://py-filelock.readthedocs.io/en/latest/concepts.html) state the limits of such locks: they are advisory, "A process that skips the lock can still write the protected file", locking "isn't always reliable on NFS", and separate machines need a central lock service.

Beyond the mechanics, the providers care first: their pages ask for these limits and state the penalties.
Researchers and companies care because a block is imposed on an address, and the RCSB PDB notes that shared university and VPN addresses reach limits sooner; a tool that is blocked fails every user behind that address.
None of the clients in the table documents a limit shared across processes, and we found no general-purpose limiter in the list above that combines a zero-burst GCRA with a file lock and anyio.

## Considered Options

1. A zero-burst GCRA limiter shared in the process, a separate concurrency cap, policies below published limits, throttling feedback and a circuit breaker, bounded retries, and one process per rate-limited host and store (chosen).
2. The token bucket of our first design, tuned against the live service.
3. A limiter library.
4. Limits held per process.

## Decision Outcome

We chose option 1.
Of the options as we defined them, it is the only one that keeps every half-open second at or below the limit after an idle period.
It is also the only one that obeys PubChem's own throttling signals and counts every process on the machine that uses one store.
The algorithm is standard, from the recommendation ITU-T I.371, and we estimate that it takes about 15 lines with one state variable, which is what makes it safe to share across event loops.
The cost is that runs which share a store wait for each other, and that we own the limiter's code and its tests.

### Rules

- The rate limiter is the Generic Cell Rate Algorithm with zero burst tolerance.
  It keeps one timestamp per host, guarded by a `threading.Lock` and read through the `Clock` port.
  Waiting happens in the caller's event loop, and the state is shared by every event loop and thread in the process.
- Concurrency is capped separately, by a `CapacityLimiter`.
- Host policies are data in `_net/policy.py`, keyed by limit group: the hosts for which one operator states one limit.
- Defaults leave a margin below each published limit.
  The RCSB Search and Data APIs get 10 requests a second and 4 connections, a fifth of the stated 500 requests per 10 seconds.
  PubChem gets 4 requests a second and 4 connections, below the 5 it states.
  Any other host gets 5 requests a second and 4 connections until its own policy page has been read and cited.
- `ftp.ncbi.nlm.nih.gov` gets its own policy in `_net/policy.py`, with a cited NCBI statement, before the product fetches the PubChem bulk files.
  Until then the default policy applies to it, 5 requests a second and 4 connections, and our own probes of that host run at 2 requests a second.
- The limiter acts on the worst throttling status among recent responses.
  At Yellow the rate halves, at Red it drops to one request a second, and Black or any 503 pauses the host and counts toward the host's circuit breaker.
- A per-host circuit breaker ends the run with exit 6 after a set number of consecutive failed requests or throttling rejections ([ADR 0013](0013-exit-codes-and-error-model.md)).
- A request is retried after a connection or read error, or after status 429, 500, 502, 503, or 504.
  It gets at most five attempts, with full jitter, and every retry passes through the limiter.
  `Retry-After` is honored up to a cap, and a longer wait fails the request.
- POST requests that only read, such as PUG-REST and GraphQL queries, may be retried.
- One process at a time talks to a rate-limited host from a given store, through an advisory file lock.
- A download resumes only with a strong ETag, any 200 answer to a ranged request restarts it from zero, and `Content-Range` is checked.
  Another record may give a host its own rule, as [ADR 0035](0035-pubchem-fetch-paths.md) does for the bulk files of NCBI, whose host sends no ETag.
- The transport passes 204 through and never assumes a JSON body on an error.
- The journal writes one line per attempt, redirect hop, and wait.
  Each line holds monotonic and wall-clock times, host, method, path with secrets redacted, status, bytes, and attempt number.
- One `Transport` contract suite runs against the in-memory fake and against the real transport on a local fault server.
- Live requests that we make while developing provsnap stay at or below these default policies and share their limits across every process on the machine, with PubChem at 4 requests a second.

### Consequences

- Good: no half-open second carries more than the host's limit after an idle period, by construction at the client, and at the server for jitter within ±60 milliseconds, as measured.
- Good: PubChem's throttling signals slow or pause the host instead of triggering retries, which is what its throttling page asks.
- Good: a long run against a failing host stops with a typed exit code, not after retrying every remaining request.
- Good: the limiter has one state variable per host, which makes it simple to test with a fake clock and to share across event loops.
- Bad: runs that share a store wait for each other at a rate-limited host, and runs from different stores are not coordinated.
- Bad: at 4 requests a second, a large PubChem run takes a quarter longer than it would at the provider's stated limit, and the RCSB rate is a fifth of the stated limit.
- Bad: we own the limiter, the breaker, and the retry code, instead of taking them from a library.
- Risk: the advisory lock binds only processes that take it, so a second tool, or provsnap with a second store, on the same address is not counted.
  We would notice through 429, 503, or Black statuses in the journal.
- Risk: the general usage policy of NCBI, which PubChem links, states a lower limit than PubChem does on its own page, so the PubChem rate may still be judged too high.
- The transport itself, with its timeouts, redirects, and encodings, is set out in [ADR 0032](0032-httpx2-behind-one-transport-module.md).

### Confirmation

- The acceptance check reads both logs: in the journal, and in the fault server's own arrival log, no half-open one-second window holds more than the host's limit.
  The journal is self-reported, and the fault server's log is the independent witness.
- Property tests drive the limiter with a fake clock and expect no window above the limit for any request pattern.
- Fault-server scenarios cover 503 storms, HTML error bodies, both forms of `Retry-After`, an ETag that changes between ranges, and a 200 answer to a range.
- A journal-completeness test compares the fault server's request count with the journal's lines.
- Nothing checks these rules yet on `dev`, which has no `_net/` package; the tests arrive with the transport milestone, before any adapter talks to a live host.

## Pros and Cons of the Options

### Zero-Burst GCRA, Shared Limits, and Provider Feedback

The rules above.

- Good, because zero burst tolerance bounds every half-open second at the client by the stated rate.
- Good, because one timestamp per host, behind a lock, is shared by every event loop and thread in the process.
- Good, because the file lock extends the limit to every process that uses the store.
- Good, because the throttling header, 503, and the breaker make PubChem's own signals decide the pace.
- Bad, because a client that never bursts is slower to start after an idle period than one that does.
- Bad, because the file lock serializes runs that share a store.

### The Token Bucket of Our First Design, Tuned Against the Live Service

A per-host token bucket with a concurrency cap, with its capacity and rate tuned once the adapters exist.

- Good, because it is the most common rate limiter and is easy to explain.
- Bad, because it admits bursts above the limit after an idle period: 9 starts in one half-open second at a rate and capacity of 5.
- Bad, because tuning against the live service means exceeding the limit to find it, which PubChem answers, if the requests do not stop, with blocks whose duration "only grows".
- Neutral, because with a capacity of 1 a token bucket behaves much like a zero-burst GCRA, while still needing a refill computation where GCRA keeps one time.

### A Limiter Library

Take a limiter from a library such as `aiolimiter`, `limits`, or PyrateLimiter.

- Good, because the code would be maintained by others.
- Bad, because `aiolimiter` runs on asyncio only, one instance per event loop, and allows a burst equal to its maximum rate.
- Bad, because `limits` and PyrateLimiter carry storage backends and strategies that provsnap does not need.
- Neutral, because PyrateLimiter now offers GCRA and a file-locked SQLite bucket for many processes, which is close to our design; we have not evaluated it against our rules.

### Limits Held Per Process

Each process keeps its own limiter, with no coordination.

- Good, because nothing is shared and nothing waits for another process.
- Bad, because a limiter inside one process cannot see a second process.
- Bad, because PubChem counts every request from a user, application, or organization against one limit, so several processes each within their own limit would exceed it.

## Open Questions and Further Research

- What is the final rate for PubChem?
  Its own page states 5 requests a second and we use 4, while the NCBI usage policy it links states 3 a second and asks for off-hours runs above 100 requests.
  A rate of 2 a second, with an off-hours warning for large runs, is the alternative; we would decide it by asking PubChem directly which statement governs its services (research priority: high).
- Should provsnap keep the full rate when PubChem reports Yellow, and back off only at Red and on a 503?
  The rule halves the rate at Yellow.
  The throttling page defines Yellow as 50% to 75% of the limit for the two usage indicators, and as moderate concurrent load for Service status.
  Our own probes saw Service status move between Green and Yellow from one second to the next while the usage indicators stayed Green, so the halving rule would slow runs for reasons unrelated to our own use.
  We would decide it from a longer series of logged headers, within the probe budget (research priority: high).
- How does `robots.txt` apply to the file hosts?
  Our probes found that the NCBI and EMBL-EBI file hosts serve `Disallow: /` to every agent, while PubChem's [throttling page](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling) points bulk users to its bulk-download host and ChEMBL's documentation lists the EMBL-EBI file host for releases.
  RFC 9309 addresses crawlers that traverse links, and provsnap fetches named files; that reading still needs to be confirmed, ideally with the providers, and written into the policy, including a ban on recursive listing walks (research priority: high).
- How long should a pause after a 503 last, and after how many consecutive rejections should the breaker trip?
  PubChem states no block duration, so any numbers are our own choice; a schedule starting at 10 seconds and doubling to 300 seconds, with the breaker at 5 consecutive rejections, is a candidate that has not been decided (research priority: medium).
- Is the RCSB PDB's 500 requests per 10 seconds one budget for the Search and Data APIs together or one each, and what is the limit of the ModelServer?
  The announcement does not say, and our policy assumes one shared budget; an inquiry to the RCSB PDB would settle it (research priority: medium).
- Does PyrateLimiter's GCRA with its SQLite bucket meet our rules, including zero burst, anyio, and the `Clock` port?
  Its `v4.6.0` release, published 2026-11-26, offers GCRA and a file-locked SQLite bucket.
  The survey behind this decision does not say which libraries it weighed, and whether that GCRA allows zero burst and works with `anyio` and the `Clock` port is unknown.
  Adopting it would remove code we own (research priority: medium).
- Should two stores on one machine share one lock directory, so that the limit is per machine rather than per store?
  It would close the gap in the first Risk above, at the cost of a global path outside the store (research priority: low).

## Related Decisions

- [ADR 0009](0009-anyio-for-concurrency.md): the anyio runtime, whose `CapacityLimiter` caps concurrency.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 6 for an upstream failure, used by the circuit breaker.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport, with its timeouts, redirects, encodings, and per-host connection limits.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the User-Agent that identifies every request.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem fetch paths, including the resume rule for NCBI's bulk files.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store whose lock files coordinate processes.

## References

1. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access).
   PubChem, NCBI, last updated 2025-05-19.
   Accessed 2026-11-28.
2. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling).
   PubChem, NCBI, last updated 2026-08-19.
   Accessed 2026-11-28.
3. [Website and Data Usage Policies](https://www.ncbi.nlm.nih.gov/home/about/policies/).
   National Center for Biotechnology Information, no date on the page.
   Accessed 2026-11-28.
4. [New API Keys for the E-utilities](https://ncbiinsights.ncbi.nlm.nih.gov/2017/11/02/new-api-keys-for-the-e-utilities/).
   NCBI Insights, 2017-11-02.
   Accessed 2026-11-28.
5. [Web APIs Overview](https://www.rcsb.org/docs/programmatic-access/web-apis-overview).
   RCSB Protein Data Bank, last updated 2026-04-10.
   Accessed 2026-11-28.
6. [Request rate limits](https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA).
   Jose Duarte, RCSB PDB, APIs @ RCSB PDB group, 2025-09-04.
   Accessed 2026-11-28.
7. [EMBL-EBI terms of use](https://www.ebi.ac.uk/about/terms-of-use/).
   EMBL-EBI, last revised 2026-10-14.
   Accessed 2026-11-28.
8. [Token bucket](https://en.wikipedia.org/wiki/Token_bucket).
   Wikipedia contributors, last edited 2026-09-14.
   Accessed 2026-11-28.
9. [Generic cell rate algorithm](https://en.wikipedia.org/wiki/Generic_cell_rate_algorithm).
   Wikipedia contributors, last edited 2025-09-11.
   Accessed 2026-11-28.
10. [I.371: Traffic control and congestion control in B-ISDN](https://www.itu.int/rec/T-REC-I.371).
    ITU-T, in-force edition 03/04.
    Accessed 2026-11-28.
11. [Rate Limiting, Cells, and GCRA](https://brandur.org/rate-limiting).
    Brandur Leach, 2015-09-18.
    Accessed 2026-11-28.
12. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.html).
    R.
    Fielding, M.
    Nottingham, and J.
    Reschke, editors, IETF, June 2022.
    Accessed 2026-11-28.
13. [RFC 6585: Additional HTTP Status Codes](https://www.rfc-editor.org/rfc/rfc6585.html).
    M.
    Nottingham and R.
    Fielding, IETF, April 2012.
    Accessed 2026-11-28.
14. [Exponential Backoff And Jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/).
    Marc Brooker, AWS Architecture Blog, 2015-03-04.
    Accessed 2026-11-28.
15. [CircuitBreaker](https://martinfowler.com/bliki/CircuitBreaker.html).
    Martin Fowler, 2014-03-06.
    Accessed 2026-11-28.
16. [RFC 9309: Robots Exclusion Protocol](https://www.rfc-editor.org/rfc/rfc9309.html).
    M.
    Koster, G.
    Illyes, H.
    Zeller, and L.
    Sassman, IETF, September 2022.
    Accessed 2026-11-28.
17. [Settings](https://docs.scrapy.org/en/latest/topics/settings.html).
    Scrapy developers, Scrapy 2.20.0 documentation, last updated 2026-11-06.
    Accessed 2026-11-28.
18. [AutoThrottle extension](https://docs.scrapy.org/en/latest/topics/autothrottle.html).
    Scrapy developers, Scrapy 2.20.0 documentation, last updated 2026-11-06.
    Accessed 2026-11-28.
19. [Accessing NCBI's Entrez databases](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html).
    The Biopython Contributors, Biopython 1.88 documentation.
    Accessed 2026-11-28.
20. [Customizing Configuration Settings](https://rcsbapi.readthedocs.io/en/latest/config/custom_configuration.html).
    RCSB PDB, rcsb-api 1.7.3 documentation.
    Accessed 2026-11-28.
21. [chembl_webresource_client/settings.py](https://raw.githubusercontent.com/chembl/chembl_webresource_client/master/chembl_webresource_client/settings.py).
    ChEMBL, EMBL-EBI, master branch, last changed 2022-05-13.
    Accessed 2026-11-28.
22. [aiolimiter](https://aiolimiter.readthedocs.io/en/stable/).
    Martijn Pieters, aiolimiter 1.3.0 documentation.
    Accessed 2026-11-28.
23. [limits](https://limits.readthedocs.io/en/stable/).
    Ali-Akber Saifee, limits 5.8.0 documentation.
    Accessed 2026-11-28.
24. [Rate Limiting Strategies](https://limits.readthedocs.io/en/stable/strategies.html).
    Ali-Akber Saifee, limits 5.8.0 documentation.
    Accessed 2026-11-28.
25. [Async Support](https://limits.readthedocs.io/en/stable/async.html).
    Ali-Akber Saifee, limits 5.8.0 documentation.
    Accessed 2026-11-28.
26. [PyrateLimiter README](https://raw.githubusercontent.com/vutran1710/PyrateLimiter/v4.6.0/README.md).
    vutran1710 and contributors, v4.6.0, 2026-11-26.
    Accessed 2026-11-28.
27. [Using synchronization primitives](https://anyio.readthedocs.io/en/stable/synchronization.html).
    AnyIO project, AnyIO 4.16.0 documentation.
    Accessed 2026-11-28.
28. [fcntl: The fcntl and ioctl system calls](https://docs.python.org/3/library/fcntl.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
29. [Concepts and design](https://py-filelock.readthedocs.io/en/latest/concepts.html).
    tox-dev, py-filelock documentation, last updated 2026-11-27.
    Accessed 2026-11-28.
