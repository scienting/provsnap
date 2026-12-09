# ADR 0060: PubChem at 4 Requests a Second, Held at Yellow and Slowed at Red

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

Provsnap's default rate for `pubchem.ncbi.nlm.nih.gov` is 4 requests a second, and a user may set a lower rate but never one above the 5 a second that PubChem's own page allows.
A run that plans more than 100 requests prints a note that recommends off-hours, as NCBI's general policy asks.
Provsnap reads the three indicators of PubChem's `X-Throttling-Control` header and keeps its rate while the worst recent status is Yellow, drops to one request a second when any indicator reads Red, and pauses at Black and on any HTTP 503.
A pause reaches every run of the user through the host lock, and the run that saw the response then halves its rate for 30 seconds.
Consecutive 503 responses end at the circuit breaker.
This record replaces the rule of [ADR 0033](0033-network-politeness.md) that halved the rate at Yellow, and the wording of [ADR 0052](0052-milestones-with-local-exit-criteria.md) that the limiter of the PubChem milestone slows whenever the server reports load.
We hold the rate at Yellow because PubChem defines Yellow for its two usage indicators as at most 75% of the limit.
Our probes also saw its Service status turn Yellow and back within seconds while our own usage read Green.

## Context and Problem Statement

[ADR 0033](0033-network-politeness.md) set the mechanics of provsnap's politeness: a zero-burst rate limiter per limit group, the hosts for which one operator states one limit, a separate cap on connections, retries with full jitter, and a circuit breaker.
It set PubChem's default at 4 requests a second and 4 connections.
It read PubChem's throttling header with one rule: Yellow halves the rate, Red drops it to one request a second, and Black or any 503 pauses the host and counts toward the breaker.
Among its open questions were three on PubChem: the final rate, whether Yellow should slow a run at all, and how long a pause lasts.
This record answers the first two, and restates the rate at Red, which ADR 0033 had already set at one request a second; [ADR 0064](0064-politeness-numbers.md) answers the third.

PubChem states its limits on two pages, which we read on 2026-11-28:

- The [programmatic access page](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access) asks "that any user, application, or organization not make more than 5 requests per second", and adds: "We cannot offer API keys or whitelists to exceed these limits."
  It also says that a PUG-REST call may last at most 30 seconds, "the default timeout on PubChem servers".
- The [dynamic request throttling page](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling) says that "Requests exceeding limits are rejected (HTTP 503 error)", and that a user who keeps exceeding the limit is blocked for a period.
  It adds: "If the excessive number of requests does not stop, then the blocking time only grows."
  It describes the `X-Throttling-Control` header, with an example line: `Request Count status: Green (0%), Request Time status: Green (0%), Service status: Green (20%)`.

The same throttling page defines the statuses.
Two indicators report the client's own usage, Request Count and Request Time.
For them, Green means "less than 50% of the permitted request limit has been used", Yellow "between 50% and 75%", and Red "more than 75%".
Black means "the limit has been exceeded and requests are being blocked".
The third indicator, Service status, "shows the concurrent usage of the service": Idle (Green), Moderate (Yellow), Busy (Red), and Overloaded (Black).
PubChem runs "many instances" behind a load balancer, so "the responses will be relative to the PubChem server instance handling the request".
It asks clients to "moderate the speed requests are sent to according to the worst-case usage feedback received".

The throttling page links the [NCBI website and data usage policies](https://www.ncbi.nlm.nih.gov/home/about/policies/) as PubChem's usage policies.
Their guidelines for scripting say "Make no more than 3 requests every 1 second", and ask users to "Run retrieval scripts on weekends or between 9 pm and 5 am Eastern Time weekdays for any series of more than 100 requests".
The same list tells users to "Send E-utilities requests to https://eutils.ncbi.nlm.nih.gov", so it is written around NCBI's E-utilities, and it does not say whether its rate governs PubChem, which states its own.

Our own measurements bear on both the rate and the statuses:

- A client spaced at exactly 5 requests a second, with 60 milliseconds of network jitter either way, put 6 arrivals into a one-second window at the server, and at 4 a second the worst case in 200 seeded trials was 5 ([ADR 0033](0033-network-politeness.md)).
  Under that jitter, the largest whole rate that keeps a one-second window at or below PubChem's 5 is 4, and the same reasoning puts NCBI's 3 at 2.
- In three PubChem requests one second apart on 2026-11-28, Service status read Green (43%), Yellow (53%), and Green (2%), while both usage indicators read Green (0%).
- The header appeared on PUG-REST and PUG-View responses, and on all 52 PubChem API responses we saved on 2026-11-27, but not on PubChem's documentation pages.

So the question this record answers is what rate provsnap uses for PubChem, what a user may change, and how provsnap responds to each status of PubChem's throttling header.

## Decision Drivers

- No one-second window at PubChem's servers holds more than the 5 requests that PubChem allows, under network jitter.
- Provsnap follows PubChem's own throttling signals, acting on the worst feedback it receives, as PubChem asks.
- A status that does not reflect provsnap's own use does not slow a run that is within its limit.
- A user can make provsnap gentler, but never less polite than PubChem asks.
- A user learns when a run is large enough that NCBI asks for off-hours, without the run being refused.
- Every rule can be tested offline, against a scripted server and a fake clock.

## Prior Art and Market

Clients of PubChem and of NCBI differ mostly in whether they pace requests at all, and few read PubChem's throttling header.

- **Biopython `Bio.Entrez`:** For NCBI's E-utilities, Biopython enforces at most 3 queries a second, or 10 with an API key, and says the off-hours rule is "up to you to obey" ([Biopython tutorial](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html)).
- **PubChemPy 1.0.5:** The module has no rate limiting and no retries, and its only sleep is a 2-second poll for an asynchronous result.
  It maps 503 to a `ServerBusyError`, documented as "Too many requests or server is busy, retry later", and raises it to the caller ([`pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/master/pubchempy.py)).
- **The `webchem` package:** This rOpenSci package's `webchem_sleep` waits 0.2 seconds before each API query by default ([`utils.R`](https://raw.githubusercontent.com/ropensci/webchem/master/R/utils.R)).
  Its PubChem functions call it, retry failed requests through `httr::RETRY`, and do not read the throttling header ([`webchem`, `pubchem.R`](https://rdrr.io/cran/webchem/src/R/pubchem.R)).
- **PubChem API Crawler:** Its default is "a rate limit of 5 calls per 3 seconds", and at the debug log level it logs the throttling status after each request ([README](https://github.com/jonasrenault/pubchem-api-crawler)).
- **The `AnnotationGx` package:** This R package parses the header, warns alike on Yellow and Red, and warns on Black, but it tests only Service status and never slows down on any status; it sleeps one second after a failed request ([`pubchem_status.R`](https://raw.githubusercontent.com/bhklab/AnnotationGx/main/R/pubchem_status.R)).

Other services send load signals that clients are asked to follow.
MediaWiki's `maxlag` parameter makes the server refuse a request while its database replicas lag.
Wikimedia asks bots to "Use `maxlag=5` (seconds)" and to pause "at least 5 seconds before trying again" ([MediaWiki, the `maxlag` parameter](https://www.mediawiki.org/wiki/Manual:Maxlag_parameter)).
GitHub's REST API asks clients that meet a rate limit to honor `retry-after`, "Otherwise, wait for at least one minute before retrying", and then to "wait for an exponentially increasing amount of time between retries" ([GitHub, best practices](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)).
The AWS SDKs offer an adaptive retry mode whose "rate limiter tracks throttling responses and adjusts the rate at which the SDK sends requests", and AWS says it "is not recommended as a general default" ([AWS SDKs, retry behavior](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html)).

| Client | Rate | Reads `X-Throttling-Control` | On a PubChem 503 |
| --- | --- | --- | --- |
| PubChemPy 1.0.5 | None | No | Raises `ServerBusyError` |
| `webchem` | A 0.2-second sleep before each query | No | Retries failed requests through `httr::RETRY` |
| PubChem API Crawler | 5 calls per 3 seconds | Logs it at the debug level | Not stated in the README |
| `AnnotationGx` | None | Parses it and warns, on Service status only | Its status check sleeps 1 second and retries |
| Provsnap | 4 a second, zero burst; 1 a second at Red | Acts on the worst of all three indicators | Pauses the limit group, and counts toward the breaker |

None of the clients we read slows down when PubChem reports Red, and none pauses on a 503, which PubChem answers with blocks that grow.
The people who care are researchers and companies whose address PubChem could block, together with everyone else behind it, and PubChem itself, which counts every request of "any user, application, or organization" against one limit.

## Considered Options

1. A default of 4 requests a second, never above 5, with an off-hours note; the rate held at Yellow, one request a second at Red on any indicator, and a pause at Black and on any 503 (chosen).
2. The rate halved at Yellow, as [ADR 0033](0033-network-politeness.md) had it.
3. A gentler response to Red on Service status alone.
4. A default of 3 requests a second, following NCBI's general policy.
5. A default of 5 requests a second, PubChem's stated limit.

Options 2 to 5 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
At 4 requests a second, the jitter we measured keeps every one-second window at PubChem at or below the 5 that PubChem allows, and 4 is the largest whole rate that does.
We follow PubChem's own page for PubChem's rate, and we take NCBI's off-hours guidance as a note to the user rather than a refusal.
Holding the rate at Yellow keeps a run that is within its limit from slowing for a status that, on Service status, moved between Green and Yellow from one second to the next in our probes.
Red on any indicator, server load included, drops the rate to one request a second, and Black or a 503 pauses the whole limit group, so provsnap still acts on PubChem's worst feedback.

### Rules

- The limit group `pubchem` holds `pubchem.ncbi.nlm.nih.gov`, an API host, at a default of 4 requests a second and 4 connections, with zero burst ([ADR 0033](0033-network-politeness.md)).
- A user may set any rate up to 5 requests a second for the group.
  A rate above 5 requests a second is rejected with `policy.rate_above_maximum`, a usage error, exit 2 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- A run that plans more than 100 requests to PubChem prints a note recommending weekends, or 9 pm to 5 am US Eastern time on weekdays, as NCBI's policy asks.
  The note neither refuses nor delays the run, and the network milestone's design keeps its threshold and window as policy data.
- Provsnap reads the three indicators of `X-Throttling-Control` (Request Count, Request Time, and Service status) from every PubChem response, and acts on the worst status among the responses of the recent window that [ADR 0064](0064-politeness-numbers.md) sets.

| Worst recent status | Action |
| --- | --- |
| Green | The policy's rate |
| Yellow | The policy's rate, unchanged |
| Red, on any of the three indicators | One request a second |
| Black | The limit group pauses, and the response counts toward the breaker |
| Any 503, with or without the header | The limit group pauses, and the 503 counts toward the breaker as a failed attempt |

- In the network milestone's design, a missing header, or one that does not parse, changes nothing; it is never read as Green.
- A pause holds every request of the limit group, those already waiting included, and its length and the breaker's threshold are those of [ADR 0064](0064-politeness-numbers.md).
  The request that drew a 503 is retried after the pause, as one of its five attempts ([ADR 0033](0033-network-politeness.md)).
- After a pause, the rate of the run that saw the response is halved for the 30-second recent window ([ADR 0064](0064-politeness-numbers.md)).
- A pause is shared: it moves the host's earliest next-request time in the per-user lock file forward, so every run of the user on the machine waits it out ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
- What the pause and the breaker count, and what resets each, are those of [ADR 0064](0064-politeness-numbers.md).
  The pause counts consecutive 503 and Black responses, and the breaker counts failed attempts and Black statuses alike, whatever the response's status, so a run that PubChem says it is blocking stops sooner.
  Consecutive 503 or Black responses open the breaker at the fifth, after pauses of 10, 20, 40, and 80 seconds.
- A 429 also pauses the limit group, for 1 second, doubling with each consecutive 429 of the group up to 60 seconds, and every pause lasts at least 1 second.
  A `Retry-After` of up to 300 seconds that PubChem states on a 429, a 503, or a redirect pauses the group for that time, and the request waits it out and is tried again ([ADR 0064](0064-politeness-numbers.md)).
- The exit criterion of the PubChem milestone reads that the rate limiter holds its rate when the server reports Yellow and slows when it reports Red.
  That wording replaces the sentence in [ADR 0052](0052-milestones-with-local-exit-criteria.md) that the limiter "must slow when the server reports load".
  M4 is now two milestones, M4a for PubChem's API path and M4b for its bulk path, as [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md) records.

### Consequences

- Good: a run keeps its pace through the swings between Green and Yellow that PubChem's Service status showed in our probes.
- Good: Red on any indicator slows provsnap, and Black or a 503 stops the group for a pause, so provsnap follows the worst feedback it receives, as PubChem asks.
- Good: the halved rate after a pause eases provsnap back toward PubChem instead of resuming at full rate.
- Good: no setting lets a user set a rate above the 5 a second that PubChem states.
- Bad: at Yellow on a usage indicator, provsnap keeps a rate that has used half to three quarters of PubChem's limit.
- Bad: provsnap's 4 requests a second is above the 3 a second of NCBI's general policy, which PubChem's throttling page calls its usage policies.
- Bad: the off-hours note is advice that the user may ignore, and provsnap never schedules a run.
- Neutral: the exit criterion that this record rewords belongs to M4a, which holds PubChem's API path ([ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md)).
- Neutral: the rule for PubChem's file host, `ftp.ncbi.nlm.nih.gov`, is not this record's.
  As [ADR 0035](0035-pubchem-fetch-paths.md) requires, "Before the PubChem adapter is built, we write a host policy for `ftp.ncbi.nlm.nih.gov`", and [ADR 0061](0061-named-files-only-on-file-hosts.md) marks that host for named files only.
- Risk: PubChem does not say over what period it counts Request Count and Request Time, so we do not know what they read at a steady 4 requests a second.
  If they read Red, provsnap would drop to one request a second for long stretches; the statuses in the run journal would show it.
- Risk: PubChem may change its statuses, their thresholds, or the header's format.
  A header that no longer parses changes nothing, so provsnap would keep its rate and still pause on a 503, and the journal would show the header that did not parse.

### Confirmation

- Nothing checks these rules yet: `dev` has no `_net/` package.
- The network milestone, M2a, adds them with their tests.
  Its fault server scripts `X-Throttling-Control` in PubChem's format, and its exit scenario reads provsnap's events and the server's own arrival log.
  It asserts that requests during a stretch of Yellow are admitted at the same interval as before it, and that no one-second window inside a stretch of Red holds more than one request.
- A run of the same tests with Yellow halving the rate, as before this record, must fail them; the review of the milestone shows that run.
- A unit test expects `policy.rate_above_maximum` for a PubChem rate above 5.
- The planner's off-hours note arrives with the engine and the PubChem adapter, M3a and M4a, and their tests check its threshold.

## Pros and Cons of the Options

### Four Requests a Second, Held at Yellow, One a Second at Red

The rules above.

- Good, because the rate keeps PubChem's windows at or below its limit under the jitter we measured.
- Good, because Red and Black on any indicator, and any 503, still slow or stop provsnap.
- Good, because a run within its limit is not slowed by brief moderate load.
- Bad, because a run keeps its full rate while a usage indicator reads Yellow.

### The Rate Halved at Yellow

The rule of [ADR 0033](0033-network-politeness.md): 2 requests a second at Yellow.

- Good, because provsnap would back off before PubChem's usage indicators reach Red.
- Bad, because Service status reached Yellow in one of three requests in our probes while our own usage read Green, so a run would halve its rate often for reasons unrelated to its own use.

### A Gentler Response to Red on Service Status

Red on Request Count or Request Time drops the rate to one request a second, while Red on Service status only halves it.

- Good, because a run would slow less when the server is busy for reasons other than provsnap.
- Bad, because PubChem asks clients to follow the worst feedback received, and Busy (Red) is PubChem's own statement that a server instance is handling "a significant number of concurrent requests".

### Three Requests a Second, Following NCBI's General Policy

Take NCBI's general guideline as the rate for PubChem.

- Good, because it would satisfy both PubChem's page and the NCBI policy it links.
- Bad, because NCBI's guideline is written around E-utilities, and PubChem states its own limit for its own services.
- Bad, because by the same reasoning from the jitter we measured, a client spaced at 3 a second can still put 4 arrivals into one second, so a margin below NCBI's 3 would set 2 a second, half of option 1.

### Five Requests a Second, PubChem's Stated Limit

Run at PubChem's limit.

- Good, because large runs would finish a fifth sooner than at 4 a second.
- Bad, because a client spaced at exactly 5 a second put 6 arrivals into a one-second window under the jitter we measured, so it would exceed PubChem's limit as the server counts it.

## Open Questions and Further Research

- What do Request Count and Request Time read when provsnap sends a steady 4 requests a second for minutes at a time?
  PubChem does not state the period over which it counts them; a series of logged headers from a live run that we approve would tell us whether 4 a second reads Green, Yellow, or Red (research priority: high).
- Does NCBI's general rate of 3 requests a second govern PubChem's services?
  PubChem's throttling page calls NCBI's page its usage policies, while its own page states 5; a written answer from PubChem would settle which statement binds (research priority: medium).
- Should the off-hours note stay silent when a run starts within NCBI's off-hours, and should it apply to NCBI's other hosts, such as the bulk host?
  NCBI's guideline names no host, and the bulk host's policy is still to be written (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record replaces the Yellow rule of ADR 0033 and the criterion's wording in ADR 0052 without editing them.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 2 for a rate above PubChem's maximum, and exit 6 for the breaker.
- [ADR 0033](0033-network-politeness.md): the limiter, the breaker, and the retries that this record's statuses drive, and the Yellow rule it replaces.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the User-Agent that names provsnap on every PubChem request.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem fetch paths whose requests this rate paces.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the PubChem milestone's criterion, which now holds the rate at Yellow and slows at Red.
- [ADR 0061](0061-named-files-only-on-file-hosts.md): the mark that PubChem's file host carries, named files only.
- [ADR 0062](0062-request-and-byte-ceilings.md): the request ceiling that bounds a PubChem run.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the per-user host lock, whose files hold the earliest time of a host's next request.
- [ADR 0064](0064-politeness-numbers.md): the pause and the halved rate after it, what the breaker counts, and the recent window that these rules use.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): the split of M4 into M4a and M4b, whose M4a carries the criterion this record rewords.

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
4. [Accessing NCBI's Entrez databases](https://biopython.org/docs/latest/Tutorial/chapter_entrez.html).
   The Biopython Contributors, Biopython 1.88 documentation.
   Accessed 2026-11-28.
5. [`pubchempy.py`](https://raw.githubusercontent.com/mcs07/PubChemPy/master/pubchempy.py).
   Matt Swain, PubChemPy, master branch, version 1.0.5.
   Accessed 2026-11-30.
6. [`webchem`, `R/utils.R`](https://raw.githubusercontent.com/ropensci/webchem/master/R/utils.R).
   rOpenSci, webchem, master branch.
   Accessed 2026-11-30.
7. [`webchem`, `R/pubchem.R`](https://rdrr.io/cran/webchem/src/R/pubchem.R).
   rOpenSci, webchem on CRAN, rendered by rdrr.io on 2025-08-08.
   Accessed 2026-11-30.
8. [PubChem API Crawler](https://github.com/jonasrenault/pubchem-api-crawler).
   Jonas Renault, GitHub, README.
   Accessed 2026-11-30.
9. [`AnnotationGx`, `R/pubchem_status.R`](https://raw.githubusercontent.com/bhklab/AnnotationGx/main/R/pubchem_status.R).
   BHKLAB, AnnotationGx, main branch.
   Accessed 2026-11-30.
10. [Manual:Maxlag parameter](https://www.mediawiki.org/wiki/Manual:Maxlag_parameter).
    MediaWiki.
    Accessed 2026-11-30.
11. [Best practices for using the REST API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api).
    GitHub Docs.
    Accessed 2026-11-30.
12. [Retry behavior](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html).
    AWS SDKs and Tools Reference Guide.
    Accessed 2026-11-30.
