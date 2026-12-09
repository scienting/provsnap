# ADR 0071: Provsnap's Transport, Not the HTTP Library, Honors the Proxy Variables

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

Provsnap's transport module reads the proxy variables, resolves the proxy for each allowlisted origin itself, and builds each origin's mounted transport with it.
The HTTP library is handed no environment to read, and builds no proxy mount of its own.
This restates the rule of [ADR 0032](0032-httpx2-behind-one-transport-module.md) that the client keeps `trust_env` on so that proxy variables are honored: they are still honored, now by provsnap.
We made the change for two reasons found in the library's source.
A `NO_PROXY` entry that names an allowlisted host exactly outranks provsnap's mount for that host, and sends its requests to a pool that provsnap did not configure.
And the library parses the environment's proxy URL, credentials included, into its process-wide URL cache.

## Context and Problem Statement

[ADR 0032](0032-httpx2-behind-one-transport-module.md) gives each allowlisted host its own mounted transport, with connection limits from the host policy as a backstop to provsnap's rate limiter.
It keeps the client's `trust_env` setting on, so that proxy variables are honored, and the run journal records, by host only, when a proxy was used.
Users in company networks rely on those variables, and [ADR 0032](0032-httpx2-behind-one-transport-module.md) lists their need among its drivers.

The library's own reading of the environment works against the mounts.
In `httpx2`, a client reads the environment's proxies only when "`allow_env_proxies = trust_env and transport is None`", and it then builds a mount for each entry that `get_environment_proxies()` returns ([httpx2 `_client.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_client.py)).
That function reads `urllib.request.getproxies()`, which, as its comment says, falls back on the system's proxy settings on Windows and macOS ([httpx2 `_utils.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_utils.py)).
A `NO_PROXY` entry for a host becomes a mount with no transport: the source's comment says that `NO_PROXY=google.com` "is marked as" the pattern `all://*google.com`, and mounts are ranked so that "Longer hostnames should match first".
So `NO_PROXY=data.rcsb.org` yields the pattern `all://*data.rcsb.org`, one character longer than provsnap's mount for `https://data.rcsb.org`, and it wins.
Our review of the network milestone's design reproduced this in the installed library without sending a request: the request fell to the client's default pool, and with entries such as `.rcsb.org` or `example.org` provsnap's mount still won.
The cost is the loss of the per-origin connection limits, not of the allowlist, because the request hook of [ADR 0032](0032-httpx2-behind-one-transport-module.md) still checks every origin.
The fault-injection tests could not see it, since their origins carry explicit ports on `localhost`, and a pattern with a port outranks one without.

The library's reading also puts a secret in memory.
From 2.17.0, `httpx2` caches the parsed form of recent URL strings, and "The cached strings, including any credentials in them, stay in memory until they are evicted" ([httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md)).
A client that reads the environment parses the proxy URL there, user-info included, and the string then stays in that cache, beside the strings whose risk [ADR 0065](0065-redacting-http-library-log-records.md) accepts.

Clients do not agree on what the proxy variables mean.
Python's `getproxies()` "scans the environment for variables named `<scheme>_proxy`, in a case insensitive approach", falls back to the system configuration on macOS and Windows, and prefers lowercase when "both lowercase and uppercase environment variables exist (and disagree)" ([Python `urllib.request`](https://docs.python.org/3/library/urllib.request.html)).
The command-line tool curl accepts `http_proxy` only in lowercase, because accepting the uppercase name "has been the source for many security problems" ([Everything curl, proxy environment variables](https://everything.curl.dev/usingcurl/proxies/env.html)).
Those problems are the httpoxy vulnerabilities of 2016, in which a CGI server places a request's `Proxy` header into `HTTP_PROXY` ([httpoxy](https://httpoxy.org/)).
A survey by GitLab found that "no standard exists for how clients should handle these variables", and that tools differ on case, leading dots, `*`, and network ranges in `NO_PROXY` ([GitLab, Can we standardize NO_PROXY?](https://about.gitlab.com/blog/2021/01/27/we-need-to-talk-no-proxy/)).

So the question this record answers is who reads the proxy variables for provsnap's requests: the library, or provsnap's transport.

## Decision Drivers

- Proxy variables are honored, as [ADR 0032](0032-httpx2-behind-one-transport-module.md) requires, for users in company networks.
- Every request to an allowlisted origin goes through that origin's mounted transport, with its connection limits.
- No proxy credential from the environment enters the library's URL cache.
- What provsnap does with the variables is written in provsnap's code and tests, not in a library's private ranking of mounts.
- The tests can give the transport any set of variables without touching the process's environment.

## Prior Art and Market

| Client | Which variables | Case | `NO_PROXY` | System proxy configuration |
| --- | --- | --- | --- | --- |
| Python `urllib.request.getproxies()` | `<scheme>_proxy` | Either; lowercase preferred, and `HTTP_PROXY` ignored when `REQUEST_METHOD` is set | Suffixes, a leading dot, and `*`, by the GitLab survey | Read on macOS and Windows when no variable is set |
| curl | `http_proxy`, `HTTPS_PROXY`, `ALL_PROXY`, and others | `http_proxy` only in lowercase; the rest in either case | A list of host names | Not covered by the page we read |
| `httpx2` with `trust_env` and no transport of the caller's | Through `getproxies()` | As Python's | Each host becomes a longer pattern that outranks a shorter mount | Through `getproxies()` |
| Provsnap | Read by its transport | Open (see Open Questions) | Matched against each allowlisted origin by its transport | Open (see Open Questions) |

Sources: [Python `urllib.request`](https://docs.python.org/3/library/urllib.request.html), [Everything curl](https://everything.curl.dev/usingcurl/proxies/env.html), and the `httpx2` source ([`_client.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_client.py); [`_utils.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_utils.py)).

The GitLab survey shows what that disagreement costs in practice ([GitLab, Can we standardize NO_PROXY?](https://about.gitlab.com/blog/2021/01/27/we-need-to-talk-no-proxy/)).
One of its customers saw pushes from its web interface fail while pushes from the command line worked, because two clients read the same variables differently.
The people who care are users behind a company proxy, whose IT department sets these variables for every program, and who expect provsnap to follow them like any other client.

## Considered Options

1. Provsnap's transport resolves each origin's proxy from the variables, and the library reads no environment (chosen).
2. The library reads the environment, as [ADR 0032](0032-httpx2-behind-one-transport-module.md) first set out, with each mounted transport given the proxy that the environment names for its origin.
3. Proxy variables ignored, with a proxy only from a provsnap setting.

## Decision Outcome

We chose option 1.
With the library reading no environment, the only mounts are provsnap's, one for each allowlisted origin, so no `NO_PROXY` entry can route a request past its origin's mount and its connection limits.
The proxy URL that the environment names reaches the library only as provsnap builds it, so the string from the environment never enters the library's URL cache.
And the rules for which variables apply live in one function of provsnap's, tested over tables of variables, rather than in a ranking of patterns that a library release could change.

Option 2 keeps the library's mounts beside provsnap's, so the ranking that let a `NO_PROXY` entry win stays in force, and the library still parses the proxy URL.
Option 3 would break the expectation of users whose proxies are set for them through the variables, which [ADR 0032](0032-httpx2-behind-one-transport-module.md) honors.

### Rules

- Proxy variables are honored, and `src/provsnap/_net/transport.py`, not the HTTP library, reads them and resolves the proxy for each allowlisted origin.
- Each mounted transport is built with the proxy that the transport resolved for its origin, or with none.
- The library is handed no environment to read, so it builds no proxy mount of its own, and no `NO_PROXY` entry can outrank provsnap's mount for an allowlisted origin.
- The environment's proxy URL never enters the library's URL cache ([ADR 0065](0065-redacting-http-library-log-records.md)).
- The run journal still records, by host only, when a proxy was used ([ADR 0032](0032-httpx2-behind-one-transport-module.md)).
- This record restates the rule of [ADR 0032](0032-httpx2-behind-one-transport-module.md) that the client keeps `trust_env` on so that proxy variables are honored: what is honored is unchanged, and who honors it changes.

### Consequences

- Good: every request to an allowlisted origin uses that origin's mount and its connection limits, whatever the user's `NO_PROXY` says.
- Good: the accepted risk of [ADR 0065](0065-redacting-http-library-log-records.md) shrinks, because no proxy credential from the environment enters the library's URL cache.
- Good: provsnap's reading of the variables can be tested with any set of variables passed to the transport, without changing the process's environment.
- Bad: provsnap owns code that the library would otherwise supply, a reader of proxy variables and a matcher of `NO_PROXY` entries, in a space where clients already disagree.
- Bad: a user whose proxy works for another client may find that provsnap reads the same variables differently, as the GitLab survey found between clients.
- Neutral: the client's `trust_env` setting no longer carries the proxy rule.
  The design of the network milestone keeps it on and gives the client a default transport of provsnap's own that refuses every request.
  The library's source shows that a client given its own transport builds no proxy mount from the environment.
- Risk: a variable that provsnap reads wrongly could send a request direct where the user meant a proxy, or through a proxy where the user meant direct.
  The fault tests are to send a request through a local proxy that only `HTTPS_PROXY` names and see it arrive there, send a request direct when `NO_PROXY` names its host exactly, and show that a `NO_PROXY` entry for another host changes nothing.

### Confirmation

- Nothing checks these rules yet: `src/provsnap/_net/transport.py` arrives with the network milestone, M2a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- A table of tests is to cover the function that resolves an origin's proxy, over sets of variables passed to it.
- The three fault cases of the Risk above check the mounts in the real transport.
- The cache test of the transport is to show that no proxy URL from the environment enters the library's cache.

## Pros and Cons of the Options

### Provsnap's Transport Resolves the Proxies

The transport reads the variables and builds each mount with its proxy, and the library reads no environment.

- Good, because no `NO_PROXY` entry can route a request past its origin's mount.
- Good, because no proxy credential from the environment enters the library's cache.
- Good, because the rules are provsnap's own and tested in provsnap's suite.
- Bad, because provsnap owns a reader of variables on which clients disagree.

### The Library Reads the Environment

The client keeps reading the proxy variables, and each mounted transport is given the proxy that the environment names for its origin.

- Good, because provsnap reads the variables exactly as the library, and Python's `getproxies()` under it, do.
- Bad, because a `NO_PROXY` entry that names an allowlisted host exactly still outranks provsnap's mount.
- Bad, because the library parses the proxy URL from the environment, credentials included, into its URL cache.

### Proxy Variables Ignored

Provsnap reads no proxy variable, and a user who needs a proxy sets it through a provsnap setting.

- Good, because provsnap's behavior would not depend on the environment at all.
- Bad, because users whose proxies are set for every program through the variables would find that provsnap alone ignores them.

## Open Questions and Further Research

- Does provsnap read the variables only, or also the system proxy configuration that Python's `getproxies()` falls back to on macOS?
  The design of the network milestone reads the variables only, so that no system setting can reach a test; that reading awaits a decision (research priority: medium).
- Which variables does provsnap read, and in which order?
  The design proposes `https_proxy`, then `HTTPS_PROXY`, then `all_proxy`, then `ALL_PROXY`, and `no_proxy` before `NO_PROXY`, the lowercase first, as Python's `getproxies()` does; provsnap's origins are all `https`, so `http_proxy` and `HTTP_PROXY` would not be read (research priority: medium).
- How does a `NO_PROXY` entry match an origin?
  The design proposes that an entry applies when it is `*`, the host itself, or a suffix of the host at a dot, with or without a leading dot, and that an entry with a port applies to that port alone.
  It also proposes that an address or a network never applies, because provsnap's origins are names (research priority: medium).
- Which proxy schemes are accepted, and what does a value that cannot be used do?
  The design proposes that a proxy must be `http` or `https`, and that any other scheme, or a value that does not parse, fails when the transport is built, as a usage error with that family's own code (research priority: low).
- Should the client's `trust_env` setting stay on once it no longer carries the proxy rule?
  A list of what else the setting governs in the locked library would tell us (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record restates a rule of ADR 0032 without editing it.
- [ADR 0013](0013-exit-codes-and-error-model.md): the usage family, under which a proxy value that cannot be used would fail.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the transport module, its mounted transports, and the rule on proxy variables that this record restates.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the network milestone, M2a, where the transport lands.
- [ADR 0065](0065-redacting-http-library-log-records.md): the library's URL cache, which no proxy URL from the environment now enters.

## References

1. [`_client.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_client.py).
   Pydantic, pydantic/httpx2, main branch.
   Accessed 2026-11-30.
2. [`_utils.py`](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/httpx2/_utils.py).
   Pydantic, pydantic/httpx2, main branch.
   Accessed 2026-11-30.
3. [httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md).
   Pydantic, pydantic/httpx2, entry 2.17.0 of 2026-11-30.
   Accessed 2026-11-30.
4. [`urllib.request`: Extensible library for opening URLs](https://docs.python.org/3/library/urllib.request.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
5. [Proxy environment variables](https://everything.curl.dev/usingcurl/proxies/env.html).
   Daniel Stenberg, Everything curl.
   Accessed 2026-11-30.
6. [httpoxy](https://httpoxy.org/).
   The httpoxy disclosure, 2016.
   Accessed 2026-11-30.
7. [We need to talk: Can we standardize NO_PROXY?](https://about.gitlab.com/blog/2021/01/27/we-need-to-talk-no-proxy/).
   Stan Hu, GitLab, 2021-01-27.
   Accessed 2026-11-30.
