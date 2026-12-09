# ADR 0065: A Log Filter Redacts the URLs of `httpx2` and Drops the Debug Records of `httpcore2` for Provsnap's Own Requests

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

While a provsnap transport is open, one logging filter keeps the secrets of provsnap's own requests out of the records that the HTTP library writes.
On the `httpx2` logger it rewrites the URL in any record about one of provsnap's own origins to the redacted form that provsnap writes everywhere else.
On the loggers of `httpcore2`, the network layer under `httpx2`, it drops the debug records of provsnap's own exchanges, which the transport marks with a context variable, and every other record passes unchanged.
We chose this because our rules for secrets require that no output of a run, debug log records included, carry a query value or a credential, while `httpx2` logs every request's full URL and `httpcore2` logs every response header as received.

## Context and Problem Statement

[ADR 0032](0032-httpx2-behind-one-transport-module.md) put the HTTP library, `httpx2`, behind one module, `src/provsnap/_net/transport.py`, and listed the behaviors that module sets instead of trusting a default.
What the library writes to Python's logging system was not on that list.

We have decided how the network edge handles secrets, in three parts.
First, a credential is bound to one origin (scheme, host, and port) and is never sent on a redirect hop to another origin, and a request body is sent again only to the same origin.
Second, query-string values are redacted by default, except for parameters that the host's policy marks as safe.
That holds everywhere a URL is written: the run journal, the retrieval manifest, the lock's `context`, the Croissant export, error text, `--json` output, and bundles.
Third, a transport error carries redacted URLs only, and does not chain an exception whose text holds an unredacted URL.
One test checks the three together, and we call it the canary sweep.
A canary value is placed in an API key, in the user-info of a proxy URL, in the query of a redirect target, and in an error body.
A run against the local fault-injection server follows, with retries, redirects, failures, and an interrupt.
Then every output, every log record at DEBUG level and every formatted traceback included, is searched for the canary in raw, percent-encoded, and base64 forms.
The sweep runs with every logger at DEBUG, the libraries' own loggers included.

Provsnap reads public data, but a URL can still carry a secret: an API key passed as a query parameter, a signed URL, or a proxy's credentials.
The semantic conventions of OpenTelemetry say that `url.full` "MUST NOT contain credentials passed via URL", and that the query values of keys such as `X-Amz-Signature`, `AWSAccessKeyId`, `Signature`, `sig`, and `X-Goog-Signature` "SHOULD be redacted by default" ([OpenTelemetry URL attributes](https://opentelemetry.io/docs/specs/semconv/registry/attributes/url/)).
The Common Weakness Enumeration (CWE) names the failure CWE-532, "Insertion of Sensitive Information into Log File" ([CWE-532](https://cwe.mitre.org/data/definitions/532.html)).
The logging cheat sheet of OWASP lists access tokens and authentication passwords among the data that "should usually not be recorded directly in the logs, but instead should be removed, masked, sanitized, hashed, or encrypted" ([OWASP Logging Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html)).

Two parts of the library write such values.

- `httpx2` writes one line at INFO level for each response, `HTTP Request:` followed by the method, the full URL, and the status, on the logger `httpx2` ([httpx2 logging guide](https://pydantic.dev/docs/httpx2/guides/logging/)).
  We read the same line, with the URL as sent and its query included, in the installed 2.16.2, the version in our lock, and on the main branch of the library's repository on the day 2.17.0 was released.
- `httpcore2` writes a trace of each exchange at DEBUG level on loggers under its own name, such as `httpcore2.http11`, and the trace of the response head holds the status line and every header ([httpx2 logging guide](https://pydantic.dev/docs/httpx2/guides/logging/)).
  The `Location` header of a redirect and a `Set-Cookie` value are printed there as received.
  In the source we read, the request itself is printed as its method only.

The problem is not new.
In `httpx`, from which `httpx2` was forked, a discussion opened in July 2023 reported that the library will "log the full URL of the HTTP request, including username and password" ([httpx discussion 2765](https://github.com/encode/httpx/discussions/2765)).
A maintainer agreed that it should change, the pull request that addressed it was closed without being merged, and the discussion was still open when we read it.
The `httpx2` changelog records no change to the line through 2.17.0, released on 2026-11-30 ([httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md)).
The library's logging guide also warns that "The exact formatting of the debug logging may be subject to change across different versions of `httpx2` and `httpcore2`" ([httpx2 logging guide](https://pydantic.dev/docs/httpx2/guides/logging/)).

Python's logging module shapes any answer in three ways ([Python `logging`](https://docs.python.org/3/library/logging.html)).
A filter may change a record in place, and since Python 3.12 it may instead return a new record, which replaces the original for the rest of that event's handling.
A filter on a logger sees only the events logged on that logger.
In the documentation's words, "events which have been generated by descendant loggers will not be filtered by a logger's filter setting, unless the filter has also been applied to those descendant loggers".
And the logging guide asks libraries to leave handlers alone, because "the configuration of handlers is the prerogative of the application developer who uses your library" ([Python Logging HOWTO](https://docs.python.org/3/howto/logging.html)).
Provsnap is a library as well as a command-line tool ([ADR 0011](0011-public-api-shape.md)), so it cannot rely on configuring a user's handlers.

One more place holds such strings, though it writes nothing.
From 2.17.0, `httpx2` caches the parsed form of "the 128 most recent URL strings of up to 2,048 characters", and "The cached strings, including any credentials in them, stay in memory until they are evicted" ([httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md)).
That cache is memory, not output, so the canary sweep does not see it; this record treats it as a risk we accept.

So the question this record answers is how provsnap keeps the secrets of its own requests out of the log records that `httpx2` and `httpcore2` write, without changing what those libraries log for other code in the same process.

## Decision Drivers

- No output of a run, debug log records included, carries a credential or a query value that the host's policy does not mark as safe.
- The canary sweep holds as worded, with every logger at DEBUG.
- Records about other code's requests in the same process are left as the library wrote them.
- A user who debugs a run still sees what provsnap requested, through the library's line or through provsnap's own events.
- A change in the library's message formats is caught by a test rather than leaking quietly.
- The client features of `httpx2` that [ADR 0032](0032-httpx2-behind-one-transport-module.md) relies on stay in use.
- The filter can never make a request fail.

## Prior Art and Market

HTTP clients in Python log what they send, and none that we read redacts by default.

- **`httpx2` and `httpx`:** the client writes the full URL at INFO, and `httpcore2` writes the response headers at DEBUG ([httpx2 logging guide](https://pydantic.dev/docs/httpx2/guides/logging/); [HTTPX logging](https://www.python-httpx.org/logging/)).
  The report that this line leaks credentials has been open since 2023 ([httpx discussion 2765](https://github.com/encode/httpx/discussions/2765)).
- **`urllib3`, under `requests`:** the connection pool logs each request at DEBUG with its scheme, host, port, method, the URL as sent, and the status, and logs `Redirecting %s -> %s` with the full target of a redirect ([`urllib3` `connectionpool.py`](https://raw.githubusercontent.com/urllib3/urllib3/main/src/urllib3/connectionpool.py)).
  The `requests` documentation warns that "Storing sensitive username and password information in an environment variable or a version-controlled file is a security risk and is highly discouraged" ([Requests advanced usage](https://requests.readthedocs.io/en/latest/user/advanced/)), which is where a proxy's credentials usually sit.
- **OpenTelemetry:** the semantic conventions put redaction at the point where a URL is recorded: no credentials in `url.full`, and the values of a listed set of signature and key parameters replaced by `REDACTED` ([OpenTelemetry URL attributes](https://opentelemetry.io/docs/specs/semconv/registry/attributes/url/)).
- **Sentry's Python SDK:** a default scrubber runs automatically and removes the values whose names are on a deny list ([Sentry, scrubbing sensitive data](https://docs.sentry.io/platforms/python/data-management/sensitive-data/)).
  A `before_send` hook "is invoked before an error or message event is sent", so that data can be scrubbed before it leaves the machine.

| Tool | What it writes | Redaction by default | Where it can be changed |
| --- | --- | --- | --- |
| `httpx2` 2.17.0 | The full URL at INFO; response headers at DEBUG, through `httpcore2` | None that its changelog records | Logging filters and handlers |
| `urllib3` | The URL as sent, and each redirect target, at DEBUG | None in the code we read | Logging filters and handlers |
| OpenTelemetry semantic conventions | `url.full` and `url.query` attributes | Credentials must not appear; listed query values should be redacted | The instrumentation that records them |
| Sentry Python SDK | Error and message events | A scrubber with a deny list | `before_send` |
| Provsnap | Its own events and errors; the library's records of its requests | Every query value except those a host policy marks as safe | One redactor, and this filter |

The people who would care are those whose runs carry a secret.
They include a user who passes an API key, one who works behind a proxy that needs credentials, and one who pastes a debug log into a bug report or a continuous-integration log.
A research group that shares the logs of a dataset build should not have to read them for keys first.

## Considered Options

1. One filter, while a transport is open, that redacts the URLs in the records of `httpx2` for provsnap's origins and drops the debug records of `httpcore2` for provsnap's exchanges (chosen).
2. The same filter on `httpx2`, with the records of `httpcore2` rewritten so that every URL in them is redacted, instead of dropped.
3. No filter: the libraries' log records named as a residual risk, and the canary sweep narrowed to leave them out.
4. Bypassing the `httpx2` client, which writes the request line, and driving the library's transport layer directly.
5. Silencing the libraries' loggers for the whole process.

## Decision Outcome

We chose option 1.
For `httpx2`, the request line is useful to a user who debugs, and its URL is the only part of it that can hold a secret.
So the filter keeps the line, and redacts the URL with the same redactor that provsnap's own events and errors use.
For `httpcore2`, the trace prints every header as received.
A filter that redacted would have to parse a message that the library has already formatted, in a format that the library says may change, and it would protect only the values it knew to look for.
Dropping the records protects every header at once, a `Set-Cookie` value included, because what is not written cannot leak.
The context variable confines the drop to provsnap's own exchanges, and the filter is attached only while a transport is open, so other code in the same process keeps the library's records as written.
The canary sweep then holds as worded, with no narrowing of the test.

Option 3 would have left the sweep weaker than the rule it checks.
Option 4 would have given up the client's request event hook, its mounted transports, and its cookie jar, on which [ADR 0032](0032-httpx2-behind-one-transport-module.md) relies.
Option 5 would change what every other user of the library in the process sees, and the logging guide leaves that kind of configuration to the application developer.

### Rules

- While at least one provsnap transport is open in a process, a logging filter is attached to the `httpx2` logger and to the loggers of `httpcore2`.
  In the network milestone's design, it is attached when the first transport of the process opens, and removed when the last one closes.
- On the `httpx2` logger, a record about one of provsnap's own origins has its URL replaced by the redacted form that provsnap writes in its own events and errors.
  In that form, every query value is replaced by a fixed mark, except for the parameters that the host's policy marks as safe.
  A record about any other origin passes unchanged.
- On the loggers of `httpcore2`, every DEBUG record written during one of provsnap's own exchanges is dropped.
  The transport marks its own exchanges with a context variable, and the filter drops a record only while that mark is set, so the records of other code's exchanges pass unchanged.
- In that design, the filter is safe to call from several threads at once, and it never raises.
- The canary sweep runs with every logger at DEBUG, the loggers of `httpx2` and `httpcore2` included, and fails if it finds the canary in any log record.
- This rule joins the behaviors that [ADR 0032](0032-httpx2-behind-one-transport-module.md) requires `src/provsnap/_net/transport.py` to set explicitly.

### Consequences

- Good: no log record that provsnap's requests cause holds a query value that its host's policy does not mark as safe, or a header value as received.
- Good: a user who sets `httpx2` to INFO still sees one line for each of provsnap's requests, with its method, host, path, and status.
- Good: other code in the same process keeps the library's records of its own requests, and once the last transport closes, the library's logging is as it was before.
- Bad: a user who debugs provsnap's requests at DEBUG loses the trace of connections and headers that `httpcore2` writes for them.
  Provsnap's own journal events still give each request's status, sizes, hops, waits, and times ([ADR 0033](0033-network-politeness.md)).
- Bad: rewriting the URL in a record of `httpx2` depends on the form of a record that the library may change in a release.
  The canary sweep runs against the locked version, so a change that lets a canary through fails the gate on the upgrade that brings it.
- Bad: because a logger's filter does not see the records of its descendant loggers, the filter must sit on each `httpcore2` logger that writes a trace, not only on the parent.
  A logger that a later release adds would escape it until the sweep found the leak.
- Neutral: while a transport is open, a record that other code writes on the `httpx2` logger about one of provsnap's own origins is redacted too.
  It loses only query values.
- Neutral: the count of open transports is state shared by the whole process, across its event loops and threads.
- Neutral: when the network milestone starts, the lock moves to `httpx2` 2.17.0 while the declared floor stays at 2.16.2, and the floor rises only if a test fails on 2.16.2 for a defect that 2.17.0 fixes.
  The filter and the canary sweep therefore have to hold on both versions, and the older one runs in the gate's lowest-version environment ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)).
- Risk: the URL cache of `httpx2` 2.17.0, which no setting or call turns off or empties, keeps some strings that provsnap cannot keep out of it.
  Provsnap hands the library URLs built from their parts, which do not enter the cache, and sends credentials only in headers.
  Its transport module also resolves proxies itself and hands the library no environment to read, so no proxy URL from the environment enters the cache ([ADR 0071](0071-transport-resolves-proxies.md)).
  Two kinds of string still enter it.
  One is the `Location` of a redirect, which the client parses even when it follows no redirect.
  The other, when that `Location` is empty or only a fragment, is the URL that provsnap sent, query included, which holds no credential.
  We accept the risk because the cache is memory, not output, so the canary sweep is unaffected, and because neither string carries a credential of provsnap's.
  Emptying the cache would need a private name of the library that any release could break.
  The risk ends when `httpx2` offers a way to turn the cache off or empty it.

### Confirmation

- Nothing checks these rules yet: `src/provsnap/_net/` does not exist on `dev`, and the transport arrives with the network milestone, M2a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- The canary sweep, a fault-server test that arrives in M2a, runs with every logger at DEBUG and searches every log record for the canary.
- The review of each milestone shows each new control's tests failing when the control is disabled in a scratch copy, so the review of M2a shows the sweep failing without the filter.
- The facts about the library's loggers were read in the installed 2.16.2 and on the main branch of the library's repository on the day 2.17.0 was released, and are read again in the installed 2.17.0 before the transport relies on them.
- The canary sweep runs on `httpx2` 2.17.0 and, in the lowest-version environment, on the declared floor, 2.16.2.

## Pros and Cons of the Options

### One Filter That Redacts `httpx2` URLs and Drops `httpcore2` Records

The filter of the Rules, attached while a transport is open.

- Good, because the canary sweep holds as worded, for both loggers.
- Good, because the request line survives with only its query values redacted.
- Good, because dropping covers every header of the trace at once, `Set-Cookie` included.
- Good, because the context variable and the attachment window leave other code's records alone.
- Bad, because a user loses the `httpcore2` trace of provsnap's requests.
- Bad, because the filter depends on the form of the library's records and on the names of its loggers.

### Rewriting `httpcore2` Records Instead of Dropping Them

The filter redacts the query of every URL that it finds in a `httpcore2` record, and keeps the record.

- Good, because a user who debugs keeps more of the trace.
- Bad, because it edits a message that the library has already formatted, in a format that the library says may change.
- Bad, because it protects only the values it knows to look for, while a header such as `Set-Cookie` holds no URL.

### A Residual Risk, and a Narrower Sweep

No filter is built, the sweep leaves the libraries' log records out, and the gap is named as an accepted risk.

- Good, because nothing is built and nothing depends on the library's record formats.
- Bad, because a user who turns on debug logging, a common first step when a run fails, would write keys and signed queries into that log.
- Bad, because the test would no longer check the rule as we wrote it.

### Bypassing the `httpx2` Client

Provsnap would drive the library's transport layer directly, below the client that writes the request line.

- Good, because the INFO line would never be written.
- Bad, because the request event hook, the mounted transports, and the cookie jar are client features that [ADR 0032](0032-httpx2-behind-one-transport-module.md) relies on, and provsnap would have to rebuild them.
- Bad, because the trace of `httpcore2` sits below the client, so its records would still need a filter.

### Silencing the Libraries' Loggers

Provsnap would raise the level of the `httpx2` and `httpcore2` loggers, or disable them, for the whole process.

- Good, because it is a few lines.
- Bad, because it changes what every other user of the library in the process sees, and the logging guide leaves that kind of configuration to the application developer.
- Bad, because a user's own configuration made after provsnap's could turn the loggers back on.

## Open Questions and Further Research

- Does any other library on provsnap's request path, such as `h11`, `anyio`, or `truststore`, log a URL or a header?
  A census of the logging calls in the locked versions of every package on that path would tell us, and should be repeated at each upgrade (research priority: medium).
- Should provsnap empty the URL cache when its last transport closes?
  It would shorten the time a redirect target stays in memory, at the cost of reaching for a private name of the library; we revisit it if `httpx2` adds a public way (research priority: low).
- Would the `httpx2` project accept a change that redacts the request line upstream?
  If it did, the half of the filter that rewrites the records of `httpx2` could go (research priority: low).
- Do users need the trace that `httpcore2` writes of provsnap's own requests when they debug a run?
  A setting that keeps it would need a record of its own, because it would weaken the sweep (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record adds a rule to ADR 0032 without editing it.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Transport` port that the transport module implements.
- [ADR 0011](0011-public-api-shape.md): provsnap is a library, so it cannot rely on configuring a user's log handlers.
- [ADR 0013](0013-exit-codes-and-error-model.md): the typed errors, which carry redacted URLs only.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport module and its explicit configuration, which gains this rule.
- [ADR 0033](0033-network-politeness.md): the journal lines, which record paths with secrets redacted.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): how an API key would sit beside the User-Agent, which that record leaves open.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the lowest-version environment, which tests the declared floor of `httpx2`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the network milestone, M2a, where the filter and the sweep land.
- [ADR 0066](0066-network-events-through-an-injected-sink.md): the network events, whose URLs are redacted by the same redactor.
- [ADR 0070](0070-one-order-for-every-error-family.md): the order of errors in a group, whose members that are not provsnap's are kept redacted before the group is chained.
- [ADR 0071](0071-transport-resolves-proxies.md): the transport's own reading of the proxy variables, which keeps the environment's proxy URL out of the library's URL cache.

## References

1. [URL attributes](https://opentelemetry.io/docs/specs/semconv/registry/attributes/url/).
   OpenTelemetry semantic conventions, attribute registry.
   Accessed 2026-11-30.
2. [CWE-532: Insertion of Sensitive Information into Log File](https://cwe.mitre.org/data/definitions/532.html).
   MITRE, CWE 5.0.
   Accessed 2026-11-30.
3. [Logging Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html).
   OWASP Cheat Sheet Series.
   Accessed 2026-11-30.
4. [Logging](https://pydantic.dev/docs/httpx2/guides/logging/).
   Pydantic, HTTPX2 documentation.
   Accessed 2026-11-30.
5. [`_send_single_request` logs sensitive data / leaks credentials, discussion 2765](https://github.com/encode/httpx/discussions/2765).
   Encode, encode/httpx, opened 2023-07-08.
   Accessed 2026-11-30.
6. [httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md).
   Pydantic, pydantic/httpx2, entry 2.17.0 of 2026-11-30.
   Accessed 2026-11-30.
7. [`logging`: Logging facility for Python](https://docs.python.org/3/library/logging.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
8. [Logging HOWTO](https://docs.python.org/3/howto/logging.html), section "Configuring Logging for a Library".
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
9. [Logging](https://www.python-httpx.org/logging/).
   Encode, HTTPX documentation.
   Accessed 2026-11-30.
10. [`urllib3` `connectionpool.py`](https://raw.githubusercontent.com/urllib3/urllib3/main/src/urllib3/connectionpool.py).
    urllib3 maintainers, main branch.
    Accessed 2026-11-30.
11. [Advanced Usage](https://requests.readthedocs.io/en/latest/user/advanced/).
    Requests contributors, Requests documentation.
    Accessed 2026-11-30.
12. [Scrubbing Sensitive Data](https://docs.sentry.io/platforms/python/data-management/sensitive-data/).
    Sentry, Python SDK documentation.
    Accessed 2026-11-30.
