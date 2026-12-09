# ADR 0064: One Table of Default Numbers for Retries, Pauses, the Breaker, Hops, Timeouts, and Response Caps

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

We fix the numbers that [ADR 0032](0032-httpx2-behind-one-transport-module.md) and [ADR 0033](0033-network-politeness.md) left open, as policy data that every limit group takes by default, and we fix what the pause and the breaker count.
Backoff is full jitter over `min(60 s, 1 s × 2^(n − 1))`.
A `Retry-After` of up to 300 seconds that a 429, a 503, or a redirect states pauses the limit group for that time, and the request waits it out and is tried again.
A 503 or a Black status pauses the limit group for 10 seconds, doubling with each consecutive one, with 300 seconds as an upper bound.
A 429 pauses it for 1 second, doubling with each consecutive 429 of the group, with 60 seconds as an upper bound.
A pause is written to the per-user host lock, so every run of the user waits it out, and the run that saw the response then halves its rate for 30 seconds.
The breaker opens at the fifth consecutive failed attempt, a Black status included, so consecutive 503 or Black responses end there, after pauses of 10, 20, 40, and 80 seconds.
A throttling status counts as recent for 30 seconds, and a request follows at most 5 redirect hops.
The timeouts are 10 seconds to connect, 30 to read, 30 to write, and 5 to wait for a pooled connection.
An idle kept-alive connection is not reused after 5 seconds.
An API request has a deadline of 120 seconds from the moment it is admitted to its host, so a busy host slows a run but never fails it.
API responses are capped at 64 MiB as served and 256 MiB decoded, one download may restart at most 3 times, and a certificate that does not verify fails at once, without a retry.
We took the numbers as one table, read by the product and the tests alike.
One number matches a provider's statement: the read timeout equals the 30 seconds that PubChem gives as the longest call; the rest are our own choice.

## Context and Problem Statement

Two earlier records set the mechanics of provsnap's network edge and left their numbers open.
[ADR 0032](0032-httpx2-behind-one-transport-module.md) takes all four phases of the HTTP client's timeout from the host policy, sets overall deadlines with `anyio.fail_after`, and caps the number of redirect hops, without giving values.
[ADR 0033](0033-network-politeness.md) retries a failed request up to five attempts with full jitter, honors `Retry-After` "up to a cap", and acts on "the worst throttling status among recent responses".
It pauses a host on Black or a 503, and ends the run "after a set number of consecutive failed requests or throttling rejections".
It asked how long a pause should last and when the breaker should trip, and named "a schedule starting at 10 seconds and doubling to 300 seconds, with the breaker at 5 consecutive rejections" as a candidate.
Our threat model adds a cap on the size of each response, as served and decompressed, because a hostile or broken server can send a body that never ends or a gzip stream that expands a thousandfold.

Few of these numbers have a provider's statement behind them:

- PubChem says that a PUG-REST call may last at most 30 seconds, "the default timeout on PubChem servers" ([PubChem, programmatic access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access)).
- PubChem states no block duration: a user who keeps exceeding its limit "will be blocked for a period of time", and the "blocking time only grows" ([PubChem, dynamic request throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling)).
- No PubChem, RCSB, or ChEMBL page that we read documents `Retry-After`, and no throttled response arrived in our probes, so we have not seen one.
  RFC 9110 gives it two forms, "either an HTTP-date or a number of seconds" ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html)).
- An earlier version of the HTTP specification recommended at most five redirects, and RFC 9110 now says only that a client "SHOULD detect and intervene" in cyclical redirects ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html)).
- The batch downloader of the wwPDB sets `MAX_RETRIES = 3` ([`BetaArchiveBatchDownloader.py`](https://cdn.rcsb.org/wwpdb/docs/BetaArchiveBatchDownloader.py)).

Our measurements bound the sizes.
The largest API response we measured is PubChem's PUG-View record for aspirin, 1,837,193 bytes uncompressed ([ADR 0032](0032-httpx2-behind-one-transport-module.md)), and a page of 10,000 rows of a PubChem assay is about 2.3 MB ([ADR 0057](0057-pubchem-bioactivities.md)).
The theoretical limit of the zlib format, whose deflate compression gzip shares, is a compression factor of "1032:1" ([zlib technical details](https://www.zlib.net/zlib_tech.html)), so without a cap on decoded bytes, a gzip body of 64 MiB could expand to about 64 GiB.
A lock is capped at 64 MiB by the draft specification ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).

The same records leave four rules unsaid.
They do not say when a request's deadline starts, or which failures the breaker and the pause count and what resets them.
Nor do they say whether a certificate that does not verify is retried like a connection error, or whether a 429 slows only its own request.

So the question this record answers is which values provsnap uses for the numbers that those records left open, and how the pause, the breaker, and the deadline count.

## Decision Drivers

- Every number is data in the host policy, which the product and the tests read alike, so no test hard-codes a value.
- Every wait is bounded, so no server can stall a run without end.
- A busy host slows a run but does not fail it.
- A throttling or failing host is left alone long enough to recover, and a run against a host that keeps failing ends.
- Where a provider states a number, the default respects it.
- No response can exhaust memory, whatever its length or its encoding.
- Every number can be tested offline, against a scripted server and a fake clock.

## Prior Art and Market

HTTP clients and proxies set the same kinds of numbers, with defaults that vary widely.

- **AWS SDKs:** Standard mode uses "exponential backoff with full jitter", `random(0, 1) × min(20,000 ms, base_delay × 2^retry)`, with a base of 1 second for throttling errors and 3 attempts by default ([AWS SDKs, retry behavior](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html)).
  The page notes that the behavior it describes "requires opting in until it becomes the default behavior".
  AWS notes that "With the default of 3 max attempts (1 initial request + 2 retries), the backoff cap is never reached".
  A delay that the server directs is clamped to at most the computed backoff plus 5 seconds.
- **gRPC:** Connection backoff starts at 1 second with a multiplier of 1.6, a jitter of 0.2, a maximum of 120 seconds, and a minimum connect timeout of 20 seconds ([gRPC connection backoff](https://raw.githubusercontent.com/grpc/grpc/master/doc/connection-backoff.md)).
- **The `urllib3` library:** `Retry` caps its computed backoff at 120 seconds, respects `Retry-After` on statuses 413, 429, and 503, and limits a longer `Retry-After` to `retry_after_max`, 21,600 seconds by default, rather than failing the request ([urllib3, `Retry`](https://urllib3.readthedocs.io/en/stable/reference/urllib3.util.html)).
- **GitHub's REST API:** Clients that meet a rate limit honor `retry-after`, "Otherwise, wait for at least one minute before retrying", and then "wait for an exponentially increasing amount of time between retries" ([GitHub, best practices](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)).
- **Envoy:** Outlier detection ejects a host after `consecutive_5xx` server errors, which "Defaults to 5", for a base time of 30 seconds "multiplied by the number of times the host has been ejected", capped by `max_ejection_time`, 300 seconds by default ([Envoy, outlier detection](https://www.envoyproxy.io/docs/envoy/latest/api-v3/config/cluster/v3/outlier_detection.proto)).
- **The `httpx` and Requests libraries:** `httpx` raises an error "after 5 seconds of network inactivity" by default, across its connect, read, write, and pool timeouts ([`httpx`, timeouts](https://www.python-httpx.org/advanced/timeouts/)).
  Its time limit on an idle keep-alive connection, `keepalive_expiry`, is 5 seconds by default ([`httpx`, resource limits](https://www.python-httpx.org/advanced/resource-limits/)).
  In Requests, "requests do not time out unless a timeout value is set explicitly", and "Without a timeout, your code may hang for minutes or more" ([Requests, advanced usage](https://requests.readthedocs.io/en/latest/user/advanced/)).
- **Scrapy:** `DOWNLOAD_TIMEOUT` is 180 seconds, `DOWNLOAD_MAXSIZE` aborts a response above 1 GiB, and `DOWNLOAD_WARNSIZE` warns above 32 MiB ([Scrapy, settings](https://docs.scrapy.org/en/latest/topics/settings.html)).
- **Redirect caps:** The Fetch standard fails at 20 redirects ([WHATWG Fetch](https://fetch.spec.whatwg.org/)), and the `Client` of `httpx` defaults to `max_redirects=20` ([`httpx`, API](https://www.python-httpx.org/api/)).
  GNU Wget also allows 20 ([GNU Wget manual](https://www.gnu.org/software/wget/manual/wget.html)), and `curl` allows 50 ([`curl` man page](https://curl.se/docs/manpage.html)).

| Number | Provsnap | Others, as cited above |
| --- | --- | --- |
| Backoff before a retry | Full jitter over `min(60 s, 1 s × 2^(n − 1))` | AWS: full jitter, capped at 20 seconds; gRPC: 1 second growing by 1.6 to 120; `urllib3`: capped at 120 seconds |
| A server's requested wait | `Retry-After` of up to 300 seconds, on a 429, a 503, or a redirect: the group pauses, and the request waits and is tried again; a longer one fails the request | `urllib3`: limited to 21,600 seconds; AWS: at most the backoff plus 5 seconds |
| Pause after throttling | A 503 or Black: 10 seconds, doubling to 300; a 429: 1 second, doubling to 60 | Envoy: 30 seconds times the number of ejections, to 300; GitHub: at least one minute, then growing |
| Breaker | 5 consecutive failed attempts, a Black status included | Envoy: 5 consecutive server errors |
| Redirect hops | 5 | An earlier HTTP specification: 5; Fetch, `httpx`, and Wget: 20; `curl`: 50 |
| Timeouts | Connect 10 seconds, read 30, write 30, pool 5 | `httpx`: 5 seconds; Requests: none; Scrapy: 180 seconds; gRPC: a minimum of 20 seconds to connect |
| Keep-alive expiry | An idle connection is not reused after 5 seconds | `httpx`: 5 seconds |
| Response size | API responses: 64 MiB served, 256 MiB decoded | Scrapy: 1 GiB per response, with a warning above 32 MiB |
| Restarts of a download | 3 | The batch downloader of the wwPDB: 3 retries |

Provsnap's numbers are mostly stricter than these defaults: a shorter cap than `urllib3` puts on a server's requested wait, fewer redirects, and smaller responses.
The people who care are users, whose runs these numbers make slower or faster to give up, and the providers, whose hosts the pauses and the breaker leave alone.

## Considered Options

1. One table of defaults, kept as policy data for every limit group (chosen).
2. The HTTP library's own defaults and limits.
3. Numbers chosen host by host, with each adapter's milestone.
4. The same table, with a deadline that also counts the waits for the host lock, for a rate slot, and in a pause.
5. A certificate that does not verify, retried like a connection error.
6. A 429 or a `Retry-After` that delays only its own request.
7. A fixed cap on resumes.
8. A breaker that counts whole requests rather than attempts.
9. No halved rate after a pause.
10. A 503 that only pauses, with no breaker.
11. A Black status that only pauses, without counting toward the breaker.
12. A request that fails when a `Retry-After` exceeds 60 seconds.
13. A 429 on the schedule of a 503, from 10 seconds.
14. A fixed cap on resumes, together with the rule that a resume without progress is a failed attempt.
15. One second for a canceled run's connections to close.
16. A pause after a 429 drawn with jitter for the attempt of the request that drew it.

Options 4 to 16 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
One table, as policy data, gives every limit group a bounded wait at every step, and the product and its tests read the same values, so a test cannot pass on a number the product does not use.
The read timeout, 30 seconds, equals the longest call that PubChem states, so provsnap does not cut short a PubChem call that the server would still finish.
The other numbers are our own choice, and the prior art above shows where each sits among other clients.
A deadline that starts when a request is admitted means that a busy host slows a run but never fails it, which option 4 would not ensure.
[ADR 0032](0032-httpx2-behind-one-transport-module.md) already rules out the library's defaults, which differ between libraries and versions, and numbers left to each adapter would leave the network milestone without values to test.

### Rules

- The numbers below are policy data, the defaults of every limit group, and the product and the tests read them from the policy.
- **Backoff:** before a retry, provsnap waits for a time drawn uniformly between zero and `min(60 s, 1 s × 2^(n − 1))`; the network milestone's design draws it from a random source that the caller passes in.
  A request still has at most five attempts ([ADR 0033](0033-network-politeness.md)), so 60 seconds is an upper bound only: the computed bound stays below it.
  A request whose five attempts all end in a status that is retried fails with `net.retries_exhausted`, exit 6.
- **Certificates:** a certificate that does not verify is never retried; the request fails at once with `net.tls_failed`, exit 6.
- **`Retry-After`:** a stated `Retry-After` is acted on only on a 429, a 503, or a redirect, in both its forms.
  When it is at most 300 seconds, the whole limit group pauses for that time, and the request itself waits and is tried again rather than failing.
  Only a `Retry-After` above 300 seconds fails the request, with `net.retry_after_too_long`, exit 6.
- **Pause:** the pause counts consecutive 503 and Black responses, and any other response resets it.
  The first pause lasts 10 seconds, and each consecutive one doubles it; 300 seconds is an upper bound only.
- **Pause after a 429:** a 429 pauses the whole limit group for 1 second, and each consecutive 429 of the group doubles the pause, with 60 seconds as an upper bound.
  Consecutive 429 responses are counted per limit group, not per request.
- Every pause, whatever drew it, lasts at least 1 second.
- A pause after a 503, a Black status, a 429, or a stated `Retry-After` moves the host's earliest next-request time in the per-user lock file forward, so every run of the user on the machine waits it out ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
- After a pause, the rate of the run that saw the response is halved for the 30-second recent window; the other runs keep their rate.
- **Breaker:** the breaker counts consecutive failed attempts to a limit group: connection errors, timeouts, 5xx statuses, 429, and failures in the middle of a body.
  A response that reports Black counts toward the breaker as well as pausing the group ([ADR 0060](0060-pubchem-rate-and-throttling-status.md)).
  A 4xx status other than 429 is the request's own fault and does not count, and any successful response resets the count.
  At the fifth consecutive failed attempt the breaker opens, and every waiting and later request to that group fails with `net.circuit_open`, exit 6.
  Consecutive 503 or Black responses open it after pauses of 10, 20, 40, and 80 seconds, before the 300-second bound is reached, and consecutive 429 responses open it after pauses of 1, 2, 4, and 8 seconds.
- **Recent window:** a throttling status counts as recent for 30 seconds, so provsnap acts on the worst status of the last 30 seconds ([ADR 0060](0060-pubchem-rate-and-throttling-status.md)).
- **Hops:** a request follows at most 5 redirect hops, and one more fails with `net.too_many_redirects`, exit 6.
- **Timeouts:** 10 seconds to connect, 30 seconds to read, 30 seconds to write, and 5 seconds to wait for a pooled connection; a phase that times out on every attempt fails with `net.timeout`, exit 6.
- **Keep-alive:** a kept-alive connection that has been idle for more than 5 seconds is not reused; the transport sets this from the policy's numbers rather than relying on the HTTP library's default ([ADR 0032](0032-httpx2-behind-one-transport-module.md)).
- **Deadline:** an API request has an overall deadline of 120 seconds, which starts when the request is admitted to its host.
  The start at admission, and the default of 120 seconds as policy data, refine the rule of [ADR 0032](0032-httpx2-behind-one-transport-module.md) that overall deadlines are set in the engine with `anyio.fail_after`.
  Time spent waiting for the host lock, for a rate slot, or in a pause does not count toward it.
  Past it, the request fails with `net.deadline_exceeded`, exit 6.
  This record sets no default deadline for a file download.
- **Response caps:** an API response is capped at 64 MiB as served and 256 MiB decoded; a larger one fails with `net.response_too_large`, exit 6.
  These caps apply to API responses, not to file downloads.
- **Restarts and resumes:** one download restarts at most 3 times, and past that it fails with `net.resume_failed`, exit 6.
  A resume that gains no byte counts as a failed attempt, against the cap of five, while a resume that makes progress goes on.
- **Cancellation:** a canceled run gives its connections in flight up to 5 seconds to close.
- **Host lock:** a process waiting for a host lock tries again every 50 milliseconds ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
- PubChem's rate, its rate at Red, and its off-hours note are those of [ADR 0060](0060-pubchem-rate-and-throttling-status.md).
- Every error above is an upstream error, exit 6 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- These rules refine [ADR 0033](0033-network-politeness.md) in four ways.
  A certificate that does not verify is no longer retried, and a 429 or a `Retry-After` pauses the whole group.
  A `Retry-After` of up to 300 seconds is waited out rather than failing the request, and the breaker counts failed attempts and Black statuses as defined here.

### Consequences

- Good: every wait in the network edge is bounded: a pause never exceeds 300 seconds, and consecutive 503 or Black responses end at the breaker after 150 seconds of pauses.
- Good: a busy host slows a run but never fails it, because a deadline does not count the waits for the host lock, for a rate slot, or in a pause.
- Good: a 4xx caused by the request itself does not open the breaker, and a successful response resets it, so the breaker reacts to a failing host, not to a bad request.
- Good: the numbers live in one place, which the product and the tests share.
- Good: a gzip body that expands without end stops at 256 MiB, four times its served cap.
- Bad: apart from PubChem's 30 seconds, the numbers are our own choice, so a provider's behavior may show some of them to be too short or too long.
- Bad: a host that answers 503 five times in a row ends the run within about two and a half minutes of pauses, so a short outage can stop a long run.
- Neutral: the 60-second cap on backoff and the 300-second cap on a pause are upper bounds only, as AWS notes of its own backoff cap at three attempts.
- Good: a server that asks for a wait of up to 300 seconds slows the run, and the request is tried again rather than failed.
- Neutral: a `Retry-After` on any other status, such as a 200 or a 500, is ignored.
- Risk: a `Retry-After` above 300 seconds fails a request that waiting would have saved.
  `net.retry_after_too_long` in the run journal would show it, and a provider that sends long values would call for its own policy.
- Risk: an API response above 64 MiB fails, though none we measured exceeds 2.3 MB.
  Each adapter's milestone checks its largest responses against the cap.

### Confirmation

- The network milestone's tests check these rules.
  `tests/unit/net/test_policy.py` checks every default number above, the keep-alive expiry among them.
  `tests/unit/net/test_retry.py`, `tests/unit/net/test_limiter.py`, and `tests/unit/net/test_limiter_scenarios.py` check the backoff, both forms of `Retry-After`, the pauses, the recent window, and the breaker.
  Through the polite client, `tests/unit/net/test_client_retries.py` checks the retries and that a certificate that does not verify is never retried.
  `tests/unit/net/test_client_hops.py` checks the hop cap, `tests/unit/net/test_client_deadlines.py` the deadline, and `tests/unit/net/test_client_gates.py` the host lock's retry.
  At the fault server, `tests/fault/test_client_storms.py` checks a 503 storm and a `Retry-After` above the cap, and `tests/fault/test_transport_exchange.py` the timeouts and the keep-alive expiry.
  `tests/fault/test_body_api.py` checks the response caps, and `tests/fault/test_download_faults.py` the resumes and the cap on restarts.
- The network milestone, M2a, adds the policy model and its tests, which read every number from the policy.
  The limiter and retry tests drive a fake clock.
  The fault server scripts 503 storms with HTML bodies, both forms of `Retry-After` and one above the cap, a stall at each phase, a trickling body, and a redirect loop.
  It also scripts bodies larger than the caps or with no length, a gzip bomb, and downloads truncated until they exhaust their restarts.
- The tests of the breaker and the pause are to cover each counting rule above: a 4xx other than 429, a Black status, and a successful response that resets the count.
  They also cover a certificate that does not verify, a `Retry-After` on a status that does not honor it, and a resume that gains no byte.
- A run of those tests with each control disabled in turn must fail them, and the review of the milestone shows each run.
  The disabled controls include no cap on `Retry-After`, a breaker that never opens, no cap on hops, and no cap on size.

## Pros and Cons of the Options

### One Table of Defaults in the Policy Data

The rules above.

- Good, because every group has a bounded wait at every step from the first network milestone.
- Good, because the product and the tests read the same numbers.
- Bad, because a default chosen for one provider applies to all until a host's policy sets its own.

### The HTTP Library's Defaults

Keep the timeouts, redirect cap, and limits that the HTTP library ships with.

- Good, because nothing would need choosing.
- Bad, because [ADR 0032](0032-httpx2-behind-one-transport-module.md) sets every behavior explicitly, since defaults differ between libraries and have changed between minor releases.
- Bad, because the library has no pause, breaker, or response cap, so those would still need numbers.

### Numbers Host by Host, with Each Adapter

Leave each number to the milestone that adds a host's adapter.

- Good, because each number could follow its provider's behavior.
- Bad, because the network milestone, which comes before any adapter, would have no values to build and test.
- Neutral, because a host's policy can still set its own values on top of these defaults when its adapter arrives.

### A Deadline That Also Counts the Waits

The same table, with an API request's 120 seconds counted from the first moment it waits, the host lock, a rate slot, and a pause included.

- Good, because a request's whole time, waits included, would be bounded.
- Bad, because a busy host would fail a run that the host was only slowing, since a long pause or a queue for the rate could use up the deadline before the request is sent.

### Certificate Failures Retried

A certificate that does not verify counts as a connection error and is retried, up to five attempts.

- Good, because a fault on the path that clears within seconds would not end the request.
- Bad, because each attempt would send the request again to a host whose identity could not be checked, and a certificate that is wrong stays wrong between attempts.

### A Pause for One Request Only

A 429 or a `Retry-After` delays the request that drew it, and the group's other requests go on.

- Good, because the other requests would not wait.
- Bad, because those requests would keep reaching a host that had just asked the client to slow down.

### A Fixed Cap on Resumes

A download may resume a fixed number of times, whether or not each resume gains bytes.

- Good, because the bound would be simple to state and to test.
- Bad, because a long download that gains bytes on each resume would fail at the cap though it was advancing, while a resume that gains nothing is the case to stop.

### A Breaker That Counts Whole Requests

The breaker counts requests whose five attempts all failed, rather than failed attempts.

- Good, because a single failed attempt would never move the count.
- Bad, because a host that fails every attempt would take up to five times as many failures to stop the run.

### No Halved Rate After a Pause

When a pause ends, the run goes on at its full rate.

- Good, because the run would finish sooner.
- Bad, because the requests that waited out the pause would arrive at full rate at a host that had just asked for one.

### A 503 That Only Pauses

A 503 pauses the group, and does not count toward the breaker.

- Good, because a run could outlast a long outage.
- Bad, because pauses do not count toward a request's deadline, so a host that answered 503 without end would hold the run in pauses without end.

### Black That Only Pauses

A Black status pauses the group but does not count toward the breaker.

- Good, because a run would ride out a short block.
- Bad, because a run that PubChem says it is blocking would keep going, where counting Black stops it sooner.

### A Request That Fails Above 60 Seconds

The group pauses for a stated `Retry-After` of up to 300 seconds, but the request that drew it fails when the stated time exceeds 60 seconds.

- Good, because a run would fail fast when a host asks for a long wait.
- Bad, because a busy host would fail a run that it was only slowing, against the rule that a deadline does not count a pause.

### A 429 on the Schedule of a 503

A 429 pauses the group for 10 seconds, doubling with each consecutive one, as a 503 does.

- Good, because one schedule would serve every throttling response.
- Bad, because the first 429 would hold the group for 10 seconds where 1 might do, and consecutive 429 responses would reach the breaker after 150 seconds of pauses rather than 15.

### A Fixed Cap on Resumes, Together with the Progress Rule

A download stops after a fixed number of resumes, and a resume that gains no byte also counts as a failed attempt.

- Good, because a download that keeps gaining a few bytes could not resume without end.
- Bad, because a long download that gains bytes on each resume would still fail at the cap, while the progress rule alone already stops a resume that gains nothing.

### One Second of Cleanup

A canceled run gives its connections in flight 1 second to close, not 5.

- Good, because a canceled run would end sooner.
- Bad, because a connection that needs longer than a second to close cleanly would be cut off.

### A Pause After a 429 Drawn for One Request

The pause after a 429 is drawn with jitter from the backoff of the request that drew it, by that request's attempt number, rather than doubling with each consecutive 429 of the group.

- Good, because the pause would follow the same backoff as a retry.
- Bad, because the length of a pause that holds the whole group would depend on one request's attempt and on a random draw, while the group's count of consecutive 429 responses gives one schedule that every request shares.

## Open Questions and Further Research

One number was settled after this record was accepted, and this record now includes it: the keep-alive expiry.

- Which attempt does n count in the backoff, the attempt that failed or the one about to start?
  The bounds before the retries are 1, 2, 4, and 8 seconds under one reading, and 2, 4, 8, and 16 under the other; both stay below the 60-second cap (research priority: low).
- When a 429 or a 503 also states a `Retry-After`, does the pause take the longer of that and its own schedule?
  Both bound the pause at 300 seconds (research priority: low).
- How does the halved rate after a pause combine with PubChem's rate at Red, one request a second?
  The lower of the two is one reading (research priority: low).
- Is 120 seconds from admission the right deadline for a PubChem API request?
  Live runs that we approve would show how often requests meet it, from the run journal (research priority: medium).
- What counts as a successful response, which resets the breaker?
  The network milestone's design reads it as a status below 400 whose body arrives whole, so a 4xx other than 429 neither counts nor resets, and a response that reports Black is not a success (research priority: low).
- Are the response caps right for the RCSB PDB's and ChEMBL's API responses?
  Each adapter's milestone measures its largest responses (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record refines rules of ADR 0032 and ADR 0033 without editing them.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 6 for every error of this record.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): the lock's own cap of 64 MiB.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the timeouts, deadlines, and hop cap whose values this record sets, and the deadline whose start and default it refines.
- [ADR 0033](0033-network-politeness.md): the retries, `Retry-After` cap, pause, breaker, and recent statuses whose values this record sets, the open question on the pause and the breaker it settles, and the four rules it refines.
- [ADR 0057](0057-pubchem-bioactivities.md): the PubChem assay pages, about 2.3 MB each, among the largest API responses we measured.
- [ADR 0060](0060-pubchem-rate-and-throttling-status.md): PubChem's rate, its rate at Red, and its off-hours note, which use the recent window, the pause, and the breaker of this record.
- [ADR 0062](0062-request-and-byte-ceilings.md): the request ceiling, which counts every hop and retry that these numbers allow.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the per-user host lock, whose waits a deadline does not count, and which a waiting process tries every 50 milliseconds.

## References

1. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access).
   PubChem, NCBI, last updated 2025-05-19.
   Accessed 2026-11-28.
2. [Dynamic Request Throttling](https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling).
   PubChem, NCBI, last updated 2026-08-19.
   Accessed 2026-11-28.
3. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.html), sections 10.2.3 and 15.4.
   IETF, June 2022.
   Accessed 2026-11-30.
4. [`BetaArchiveBatchDownloader.py`](https://cdn.rcsb.org/wwpdb/docs/BetaArchiveBatchDownloader.py).
   wwPDB, served by the RCSB PDB.
   Accessed 2026-11-28.
5. [zlib Technical Details](https://www.zlib.net/zlib_tech.html).
   Jean-loup Gailly and Mark Adler.
   Accessed 2026-11-30.
6. [Retry behavior](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html).
   AWS SDKs and Tools Reference Guide.
   Accessed 2026-11-30.
7. [gRPC Connection Backoff Protocol](https://raw.githubusercontent.com/grpc/grpc/master/doc/connection-backoff.md).
   The gRPC authors, master branch.
   Accessed 2026-11-30.
8. [`urllib3.util`](https://urllib3.readthedocs.io/en/stable/reference/urllib3.util.html).
   `urllib3` documentation, stable.
   Accessed 2026-11-30.
9. [Best practices for using the REST API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api).
   GitHub Docs.
   Accessed 2026-11-30.
10. [Outlier detection (proto)](https://www.envoyproxy.io/docs/envoy/latest/api-v3/config/cluster/v3/outlier_detection.proto).
    Envoy documentation, 1.41.0-dev.
    Accessed 2026-11-30.
11. [Timeouts](https://www.python-httpx.org/advanced/timeouts/).
    `httpx` documentation.
    Accessed 2026-11-30.
12. [Advanced Usage](https://requests.readthedocs.io/en/latest/user/advanced/).
    Requests documentation, latest.
    Accessed 2026-11-30.
13. [Settings](https://docs.scrapy.org/en/latest/topics/settings.html).
    Scrapy developers, Scrapy 2.20.0 documentation.
    Accessed 2026-11-30.
14. [Fetch Standard](https://fetch.spec.whatwg.org/), "HTTP-redirect fetch".
    WHATWG, living standard.
    Accessed 2026-11-30.
15. [API](https://www.python-httpx.org/api/).
    `httpx` documentation.
    Accessed 2026-11-30.
16. [GNU Wget 1.25.0 Manual](https://www.gnu.org/software/wget/manual/wget.html).
    Free Software Foundation.
    Accessed 2026-11-30.
17. [`curl` man page](https://curl.se/docs/manpage.html).
    The `curl` project, `curl` 8.23.1.
    Accessed 2026-11-30.
18. [Resource Limits](https://www.python-httpx.org/advanced/resource-limits/).
    `httpx` documentation.
    Accessed 2026-12-03.
