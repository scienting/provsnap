# ADR 0032: The `httpx2` Client Behind One Transport Module, Configured Explicitly

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap uses `httpx2`, declared as `httpx2>=2.16.2,<3` and pinned exactly in `pixi.lock`, and only `src/provsnap/_net/transport.py` imports it.
That module sets every behavior that matters instead of relying on a default.
Those behaviors are the encodings it asks for and accepts, how bodies are read and decoded, redirects, all four timeouts, and the TLS (Transport Layer Security) trust source.
They also include cookies and proxies, the User-Agent, per-host connection limits, and the mapping of errors.
We chose `httpx2` because it is the actively developed line of the `httpx` API and the only one with its security fixes, runs on `anyio`, and passed every probe.
We configure it explicitly because its defaults vary by interpreter and have changed between minor releases.

## Context and Problem Statement

Every byte provsnap pins arrives over HTTP, so the client library decides how faithfully those bytes are stored, which hosts are contacted, and how a run fails.
We settled the client before the first milestone, rather than when the transport is built.

We checked the candidate clients on 2026-11-27 against package metadata, and in a prototype against local servers, on CPython 3.12 and 3.15.
The prototype results below are our own measurements; the package facts are linked to their sources.

- `httpx2` is a fork of `httpx` 0.28.1 maintained by Pydantic Services Inc., under the BSD-3-Clause license.
  Its [changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md) calls its first release "a fork of `httpx` maintained by Pydantic", forked from `httpx 0.28.1`.
  Its [package record](https://pypi.org/pypi/httpx2/json) gives version 2.16.2, uploaded on 2026-11-16, with the license `BSD-3-Clause` and the maintainer Pydantic Services Inc.
  By our count from package metadata, 2.16.2 is one of 22 final releases since 2.0.0 shipped in May 2026.
  It is built on `anyio` and has only pure-Python, permissively licensed dependencies.
  It passed every probe of our prototype on both `anyio` backends: async streaming, ranges and `If-Range`, redirect control, per-host limits and timeouts, headers on 429 and 503 responses, proxy variables, and TLS trust.
  Its weaknesses are its short history, one dominant committer, and loose versioning: minor releases have changed the TLS defaults (2.3.0), the Python floor (2.15.0), and cookie ordering (2.16.0), all recorded in its changelog.
- `httpx` shipped [0.29.0 on 2026-11-26](https://pypi.org/pypi/httpx/json), still classified "Development Status :: 4 - Beta", and is in low-level maintenance.
  Its [contributing guide](https://raw.githubusercontent.com/encode/httpx/master/.github/CONTRIBUTING.md) says "HTTPX is entering a period of low-level maintenance" and "We're not planning further feature development for HTTPX".
  It lacks the security fixes of `httpx2`, and its 1.0 redesign moved to [`hip`](https://www.encode.io/hip/), which says "we're currently in early stages design" and shows only synchronous examples.
- `aiohttp` 3.14 is mature and independent, and it has three drawbacks here: it runs on asyncio only, as an ["Asynchronous HTTP Client/Server for asyncio"](https://docs.aiohttp.org/en/stable/index.html), it needs five compiled packages by our count, and its defaults are unsafe for this use.
  Its [client reference](https://docs.aiohttp.org/en/stable/client_reference.html) states that redirects are followed by default, that the default timeout is a total of 300 seconds, and that `ClientTimeout` has `total`, `connect`, `sock_connect`, and `sock_read` fields, so there is no write timeout.
- The defaults of `httpx2` depend on the interpreter and the platform: its default `Accept-Encoding` is `gzip, deflate` on Python 3.12 and `gzip, deflate, zstd` on 3.15.
  On Linux its default TLS trust is the environment's certificate authority (CA) bundle, not the operating system's store.
  Its defaults also include cookie persistence: a default client stores cookies and sends them back, and in our probes PubChem set one that expires after a year.
  The [httpx client reference](https://www.python-httpx.org/api/), whose API `httpx2` keeps, describes the client as having "cookie persistence".

Decompression is also an attack surface: [CWE-409](https://cwe.mitre.org/data/definitions/409.html), an entry in the Common Weakness Enumeration (CWE), describes a product that "does not handle or incorrectly handles a compressed input with a very high compression ratio that produces a large output".
The advisory [`GHSA-8xx6-hgc6-gc2m`](https://github.com/advisories/GHSA-8xx6-hgc6-gc2m), from the GitHub Advisory Database, found that `httpx2` before 2.12.0 "fully decompressed each network read before yielding content to the application", so that "a 64 KiB compressed chunk can expand to about 64 MiB in one allocation", even when streaming.
In our prototype, the flaw fixed in `httpx2` still reproduces in `httpx` 0.29.0: 192 MiB peak for `httpx` against 3.2 MiB for `httpx2`.
`urllib3` had the same class of flaw, fixed in 2.6.0 ([`GHSA-2xpw-w6gg-jr37`](https://github.com/advisories/GHSA-2xpw-w6gg-jr37)).

Encodings and byte ranges also matter for storage, because provsnap stores files byte for byte and resumes downloads with Range requests.
[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html) defines the `identity` token "as a synonym for 'no encoding'", which is how a client asks for the bytes as stored.
For API responses the cost of `identity` is large: a PubChem PUG-View record measured 1,837,193 bytes as identity and 189,811 bytes as gzip, and an RCSB GraphQL response 12,885 against 2,652 bytes, with identical decoded bodies.

## Decision Drivers

- The bytes in the blob store are the bytes the server sent, on every interpreter and with every installed extra.
- Provsnap contacts only the hosts an adapter declares, over HTTPS, including after a redirect.
- A malicious or broken server cannot exhaust memory or disk through compression.
- The client runs under `anyio` on both its backends ([ADR 0009](0009-anyio-for-concurrency.md)).
- Behavior does not change with a library's minor release without a test noticing.
- Replacing the library touches one module.
- The runtime dependency closure stays free of GPL licenses ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)), and the client adds no compiled packages.
- Users in company networks can supply their own proxy and CA certificates.

## Prior Art and Market

The Python HTTP clients differ most in their defaults, and the defaults are what decide what a tool sends.

| Library | Version read | Async | Redirects by default | Default timeout | Proxy variables by default | TLS trust by default | Maintenance |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `httpx2` | 2.16.2 | Yes, on anyio | Not followed | 5 seconds of inactivity, as in `httpx` | Honored (`trust_env=True`) | macOS: operating-system store through `truststore`; Linux: the environment's OpenSSL CA bundle (our probe); `SSL_CERT_FILE` and `SSL_CERT_DIR` first | Pydantic; 2.16.2 on 2026-11-16 |
| `httpx` | 0.29.0 | Yes, on anyio | Not followed | 5 seconds of inactivity | Honored | `certifi` bundle | Low-level maintenance |
| `aiohttp` | 3.14.5 | asyncio only | Followed | 300 seconds total | Ignored unless `trust_env=True` | Not covered by the pages we read | `aio-libs`, active |
| `requests` | 2.34.2 | No | Followed, except for HEAD | Not covered by the pages we read | Read, according to the `aiohttp` documentation | Not covered by the pages we read | Active |
| `urllib3` | 2.8.0 | No | Up to 3 | Not covered by the pages we read | Not covered by the pages we read | Not covered by the pages we read | Active |
| `niquests` | 3.21.3 | Yes, `AsyncSession` | Not covered by the pages we read | Not covered by the pages we read | Not covered by the pages we read | Operating-system store | One main committer, by our count |

Sources: the [httpx client reference](https://www.python-httpx.org/api/), [quickstart](https://www.python-httpx.org/quickstart/), [timeouts](https://www.python-httpx.org/advanced/timeouts/), and [environment variables](https://www.python-httpx.org/environment_variables/) pages; the [httpx2 migration guide](https://pydantic.dev/docs/httpx2/get-started/migration/); the [aiohttp client reference](https://docs.aiohttp.org/en/stable/client_reference.html) and [advanced usage](https://docs.aiohttp.org/en/stable/client_advanced.html); the [requests quickstart](https://requests.readthedocs.io/en/latest/user/quickstart/) and [advanced usage](https://requests.readthedocs.io/en/latest/user/advanced/); the [urllib3 user guide](https://urllib3.readthedocs.io/en/stable/user-guide.html); and the [niquests documentation](https://niquests.readthedocs.io/en/latest/) and [quickstart](https://niquests.readthedocs.io/en/latest/user/quickstart.html).

The [httpx2 migration guide](https://pydantic.dev/docs/httpx2/get-started/migration/) says that `httpx2` "has the same public API" as `httpx` 0.28.1, that "The main thing that changed is the name", and that the two packages "can be installed in the same environment, at the same time".
The `httpx2` [package description](https://pypi.org/pypi/httpx2/json) gives the reason for the fork: "With HTTPX itself seeing limited activity recently, Pydantic is picking up stewardship under the HTTPX2 name".
The migration guide also says that `httpx2` verifies TLS against "the operating system's trust store, via `truststore`" (on Linux in a pixi environment our probe found the environment's CA bundle instead), and that "The `SSL_CERT_FILE` and `SSL_CERT_DIR` environment variables are still honored first".
It also says that its `alias_httpx()` helper is for "Applications only, never libraries", so provsnap does not call it.

The `httpx` documentation, whose API `httpx2` keeps, describes the features that the Rules use, and its [httpx compatibility guide](https://www.python-httpx.org/compatibility/) explains why redirects are off by default: "auto-redirects can easily mask unnecessary network calls being made".
The [httpx timeouts page](https://www.python-httpx.org/advanced/timeouts/) names four timeouts, "connect, read, write, and pool", with no total deadline.
Its [transports page](https://www.python-httpx.org/advanced/transports/) describes `mounts`, which route a request to a transport by URL pattern "from most specific URL patterns … to least specific ones".
Its [async page](https://www.python-httpx.org/async/) distinguishes `aiter_bytes()` from `aiter_raw()`, which streams "the raw response bytes, without applying content decoding", and its [event hooks](https://www.python-httpx.org/advanced/event-hooks/) run a `request` hook "after a request is fully prepared, but before it is sent to the network".

Besides following redirects and the 300-second total, `aiohttp` [does not read proxy variables](https://docs.aiohttp.org/en/stable/client_advanced.html) "Contrary to the requests library", and decompresses response bodies automatically (`auto_decompress`, "True by default").
It does offer native per-host connection limits, `TCPConnector(limit_per_host=...)`; the [httpx client reference](https://www.python-httpx.org/api/) shows `Limits` only for the whole client, so `httpx2` gets per-host limits through one mounted transport per host.

[`requests`](https://requests.readthedocs.io/en/latest/user/advanced/) "does not provide any kind of non-blocking IO", and its Session "persists cookies across all requests".
[`urllib3`](https://urllib3.readthedocs.io/en/stable/user-guide.html) retries three times and follows up to three redirects by default, and its [`Retry`](https://urllib3.readthedocs.io/en/stable/reference/urllib3.util.html) honors `Retry-After` by default.
Neither is asynchronous, so neither fits a client built on `anyio`.

[`niquests`](https://niquests.readthedocs.io/en/latest/) supports HTTP/1.1, HTTP/2, and HTTP/3 and uses the operating system's trust store, through `urllib3.future`.
The [`urllib3.future` README](https://raw.githubusercontent.com/jawah/urllib3.future/main/README.md) states that "In-place replacement is the default" and that "Packages in the same Python environment that import `urllib3` will use `urllib3.future` too".
It adds that the default wheel includes a small `.pth` startup script, which it describes as open to inspection, that recreates the `urllib3` package directory.
A library that changes which `urllib3` every other package in the user's environment imports is not one provsnap can impose.

Three further parts support the Rules, beginning with TLS trust: [truststore](https://truststore.readthedocs.io/en/latest/), which gives `httpx2` its default trust on macOS, exposes "native system certificate stores … through an `ssl.SSLContext`-like API", on macOS through the Security framework and on Linux through OpenSSL.
It says that `inject_into_ssl()` "must not be used by libraries", which should "use `truststore.SSLContext` directly".
Python's [`ssl` documentation](https://docs.python.org/3/library/ssl.html) notes that for `load_default_certs` "there's no easy way to know whether this method succeeds", which is one reason we record the trust source in the journal.

The second part, bounded decoding, rests on the gzip format itself: [RFC 1952](https://www.rfc-editor.org/rfc/rfc1952.txt) says that "A gzip file consists of a series of 'members'", each with a CRC-32 and the uncompressed size modulo 2^32.
Python's [`zlib`](https://docs.python.org/3/library/zlib.html) `decompressobj` takes a `max_length` and keeps input beyond it in `unconsumed_tail`.
It exposes bytes past the end of a member in `unused_data`, and sets `eof` "to distinguish between a properly formed compressed stream, and an incomplete or truncated one".
These `zlib` features are the pieces of provsnap's own size-bounded, member-checked reader.

Third, cookies can be refused with the standard library alone: Python's [`http.cookiejar`](https://docs.python.org/3/library/http.cookiejar.html) allows a `CookiePolicy` to refuse every cookie through `set_ok` and `return_ok`, and the `httpx2` changelog records that since 2.16.0 "A custom policy set with `client.cookies.jar.set_policy()` now applies to outgoing requests".

Researchers and companies evaluating provsnap care that a lock built on one machine stores the same bytes on another, which depends on what the client asks for, not only on what the server holds.
Companies whose networks route traffic through a proxy that inspects TLS need to add their own CA and proxy settings, and need to see in the journal which trust source was used.

## Considered Options

1. `httpx2` behind one transport module, with every behavior set explicitly (chosen).
2. `httpx` `0.29.x`.
3. `aiohttp` `3.14.x`.
4. `niquests`.
5. The `httpx` 1.0 prereleases, and `hip`.
6. Trusting the library's defaults.

## Decision Outcome

We chose option 1.
`httpx2` is the actively developed line of the `httpx` API and the only one with its security fixes, it runs on `anyio`, and it passed every probe on both backends.
We contain its weaknesses in two ways: a declared range with an exact pin, and every behavior set in one module.
Explicit configuration makes what provsnap sends independent of the interpreter, the installed extras, and the library's defaults, and the fallbacks stay one file away.

### Rules

Provsnap uses `httpx2`, declared as `httpx2>=2.16.2,<3`, pinned exactly in `pixi.lock`, taken from conda-forge, and without the `http2` extra in 0.1.
Only `src/provsnap/_net/transport.py` imports it, and that module sets every behavior that matters instead of relying on a default:

- **Encoding:** File downloads and every Range request send `Accept-Encoding: identity`, and a response with any other `Content-Encoding` is rejected.
  Hosts that the host policy marks as API hosts may be sent `Accept-Encoding: gzip`.
  Bodies are read only through `aiter_raw()`, and gzip is decoded by provsnap's own size-bounded, member-checked zlib reader, never by the library's decoder.
  The blob store keeps bytes as served, and the catalog records their content encoding.
- **Redirects:** `follow_redirects=False`, so provsnap follows each hop itself, against the adapter's HTTPS-only host allowlist, with a cap on the number of hops, and records every hop in the run journal.
  A `request` event hook, which refuses a host that is not allowlisted before connecting, is a second layer.
- **Timeouts:** All four phases of `Timeout(connect, read, write, pool)` come from the host policy.
  Overall deadlines are set in the engine with `anyio.fail_after`.
- **TLS:** The client gets an explicit `ssl.SSLContext`, with `truststore` on macOS and OpenSSL defaults on Linux.
  It honors `SSL_CERT_FILE` and `SSL_CERT_DIR`, a provsnap setting adds an extra CA bundle, and the run journal records the trust source.
- **Cookies and proxies:** The client gets a cookie jar that stores nothing.
  `trust_env` stays on, so proxy variables are honored, and the run journal records, by host only, when a proxy was used.
- **Identification and limits:** Every request carries provsnap's own User-Agent, with a contact address that users can replace with their own ([ADR 0034](0034-user-agent-with-a-contact-address.md)).
  Each allowlisted host gets its own mounted transport, with connection limits from the host policy as a backstop to provsnap's own rate limiter ([ADR 0033](0033-network-politeness.md)).
- **Errors:** Every `httpx2` exception is mapped to one of provsnap's typed errors, and no `httpx2` type crosses the `Transport` port.

Separately from the module, provsnap requires `anyio` 4.14.2 or later: `httpx2` and the engine share one `anyio`, and the `anyio` advisories of September 2026 were fixed in 4.14.2.

The fallbacks, in order, are `httpx` `0.29.x`, which is an import rename, and then `aiohttp`.

### Consequences

- Good: provsnap itself sets the `Accept-Encoding` it sends and the encodings it accepts, how bodies are read and decoded, its User-Agent, redirect handling, all four timeouts, the TLS trust source, cookie handling, and per-host connection limits.
  None of these depends on the Python version, the installed extras, or a library default.
- Good: on API hosts, gzip cut the transfer by a factor of 5 to 10 in the two responses we measured.
- Good: replacing the library touches one file and must pass the transport's contract suite, because no other module sees a name from `httpx2`.
- Bad: provsnap owns code that a library would otherwise supply: redirect following, gzip decoding, and error mapping.
  Each piece is meant to be small, and each will be tested against the local fault-injection server that arrives with the transport milestone.
- Bad: each `httpx2` upgrade is its own change, because minor releases have changed behavior before.
- Risk: lower layers, such as the TLS handshake itself, can still vary with the platform's OpenSSL.
- Risk: `httpx2` depends on one dominant committer; if it stalls, the first fallback is an import rename to `httpx`, which lacks its security fixes, and the second is `aiohttp`.
  We would notice through its release history and its advisory feed.

### Confirmation

- On `dev`, the layering guard in `tests/_guards/layering.py`, tested by `tests/unit/test_guard_layering.py`, fails the gate if any module other than `src/provsnap/_net/transport.py` imports `httpx2`, `httpcore2`, `h11`, `httpx`, `httpcore`, `urllib3`, `requests`, `aiohttp`, `niquests`, or `pycurl`.
- `pyproject.toml` declares `httpx2>=2.16.2,<3`, and `pixi.toml` pins `httpx2 = "==2.16.2"`.
- The `Transport` contract suite and the local fault-injection server, which arrive with the transport milestone, check each rule:
    - An unexpected `Content-Encoding` fails, and the library's decoder is never reached.
    - Oversized and decompression-bomb bodies end in a typed error.
    - A redirect to an undeclared host is refused before connecting.
    - No cookie is sent back.
    - The journal records a proxy's host.
    - Every `httpx2` exception maps to a typed error.

## Pros and Cons of the Options

### The `httpx2` Client Behind One Transport Module, Configured Explicitly

The Rules above.

- Good, because it is the actively developed line of the `httpx` API and the only one with its security fixes, such as the decompression fix of 2.12.0.
- Good, because it runs on `anyio`, as the engine does, and passed every probe on both backends.
- Good, because its dependencies are pure Python and permissively licensed.
- Bad, because it is young, depends on one dominant committer, and has changed defaults in minor releases.
- Neutral, because its weaknesses are contained in one module, behind a port with a contract suite.

### The Original `httpx`, 0.29 Series

The original library, which has the same API.

- Good, because it has the same API and behaved identically in our probes of streaming, ranges, redirects, per-host limits, timeouts, and headers, so switching is an import rename.
- Bad, because it is in low-level maintenance, and a decompression flaw fixed in `httpx2` still reproduces in it.
- Bad, because its default TLS trust is the `certifi` bundle.
- Neutral, because it is the first fallback.

### The `aiohttp` Client, 3.14 Series

A mature, independent asynchronous client.

- Good, because it is mature and independent, with native per-host connection limits.
- Bad, because it runs on asyncio only, needs compiled packages, and has unsafe defaults: it follows redirects, applies a 300-second total timeout, and has no write timeout.
- Bad, because it ignores proxy variables unless told otherwise and decompresses bodies by default.
- Neutral, because it is the second fallback.

### The `niquests` Client

A requests-compatible client with HTTP/2 and HTTP/3.

- Good, because it supports HTTP/2 and HTTP/3 and uses the operating system's trust store.
- Bad, because its dependency `urllib3.future` (`urllib3-future` on PyPI) installs a `.pth` startup script, run at every interpreter start, that recreates the `urllib3` package directory from its own copy when files of both projects are mixed there.
  By default, it also replaces `urllib3` for the whole environment ([`urllib3.future` README](https://raw.githubusercontent.com/jawah/urllib3.future/main/README.md)).
- Bad, because it is not documented to run under `anyio` or trio.

### The `hip` Redesign and the `httpx` 1.0 Prereleases

The redesign of `httpx`.

- Good, because it is the maintainers' own direction.
- Bad, because both are sync-only and in early design.
- Bad, because a resolver that allows prereleases would sort `1.0.dev` above 0.29.0 and install the redesign in place of the async API.

### Trusting the Library's Defaults

Construct a default client and change only what breaks.

- Good, because it is less code.
- Bad, because the defaults vary by interpreter and change between minor releases, so a library upgrade could change what provsnap sends.
- Bad, because a default client stores cookies and sends them back, carrying state that the journal does not show.

## Open Questions and Further Research

- Should provsnap enable HTTP/2 after 0.1?
  It would reduce connections to API hosts at the cost of the `h2` parser surface and fault-server cases of its own; a benchmark of a PubChem annotation run with and without it would decide (research priority: medium).
- How healthy will `httpx2` be in a year?
  Its release rate, the share of commits from its main committer, and its advisory response would tell us whether to keep it or move to a fallback; we would review them at each upgrade (research priority: medium).
- Should file downloads also accept gzip where the stored file is itself the `.gz` the server holds?
  Our probes suggest that some file hosts serve the same stored bytes under either request; byte ranges and validators would still need to be checked host by host (research priority: low).
- Which TLS trust source do users in company networks actually need?
  A short survey of evaluating companies would tell us whether the extra CA bundle setting is enough or whether Linux users need the operating system's store by default (research priority: low).

## Related Decisions

- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): the GPL-free runtime closure that the dependencies of `httpx2` keep.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Transport` port that this module implements.
- [ADR 0009](0009-anyio-for-concurrency.md): the `anyio` runtime that `httpx2` shares, and `anyio.fail_after` for deadlines.
- [ADR 0012](0012-typer-with-a-cli-contract-test.md): the rest of the planned stack, already decided when the client was chosen.
- [ADR 0033](0033-network-politeness.md): the rate limiter, retries, and host policies behind the transport.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the User-Agent and its contact address.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the environments and dependency floors that pin `httpx2`.
- [ADR 0056](0056-dependency-updates.md): how dependency updates, including each `httpx2` upgrade, are proposed.

## References

1. [httpx2 changelog](https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpx2/CHANGELOG.md).
   Pydantic, pydantic/httpx2, latest entry 2.16.2, 2026-11-16.
   Accessed 2026-11-28.
2. [httpx2 package record](https://pypi.org/pypi/httpx2/json).
   Python Package Index, httpx2 2.16.2, 2026-11-16.
   Accessed 2026-11-28.
3. [httpx package record](https://pypi.org/pypi/httpx/json).
   Python Package Index, httpx 0.29.0, 2026-11-26.
   Accessed 2026-11-28.
4. [Contributing to HTTPX](https://raw.githubusercontent.com/encode/httpx/master/.github/CONTRIBUTING.md).
   Encode, encode/httpx.
   Accessed 2026-11-28.
5. [hip](https://www.encode.io/hip/).
   Encode, hip v0.2.
   Accessed 2026-11-28.
6. [Welcome to AIOHTTP](https://docs.aiohttp.org/en/stable/index.html).
   aio-libs, aiohttp 3.14.5 documentation.
   Accessed 2026-11-28.
7. [Client Reference](https://docs.aiohttp.org/en/stable/client_reference.html).
   aio-libs, aiohttp 3.14.5 documentation.
   Accessed 2026-11-28.
8. [Advanced Client Usage](https://docs.aiohttp.org/en/stable/client_advanced.html).
   aio-libs, aiohttp 3.14.5 documentation.
   Accessed 2026-11-28.
9. [Developer Interface](https://www.python-httpx.org/api/).
   Encode, HTTPX documentation.
   Accessed 2026-11-28.
10. [CWE-409: Improper Handling of Highly Compressed Data (Data Amplification)](https://cwe.mitre.org/data/definitions/409.html).
    MITRE, CWE 5.0.
    Accessed 2026-11-28.
11. [GHSA-8xx6-hgc6-gc2m: Streaming response decompression does not bound peak memory](https://github.com/advisories/GHSA-8xx6-hgc6-gc2m).
    GitHub Advisory Database, from pydantic/httpx2, 2026-08-18.
    Accessed 2026-11-28.
12. [GHSA-2xpw-w6gg-jr37: urllib3 streaming API improperly handles highly compressed data](https://github.com/advisories/GHSA-2xpw-w6gg-jr37).
    GitHub Advisory Database, from urllib3/urllib3, 2025-12-05.
    Accessed 2026-11-28.
13. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.html).
    R.
    Fielding, M.
    Nottingham, and J.
    Reschke, editors, IETF, June 2022.
    Accessed 2026-11-28.
14. [QuickStart](https://www.python-httpx.org/quickstart/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
15. [Timeouts](https://www.python-httpx.org/advanced/timeouts/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
16. [Environment Variables](https://www.python-httpx.org/environment_variables/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
17. [Migrating from HTTPX](https://pydantic.dev/docs/httpx2/get-started/migration/).
    Pydantic, HTTPX2 documentation.
    Accessed 2026-11-28.
18. [Quickstart](https://requests.readthedocs.io/en/latest/user/quickstart/).
    Requests contributors, Requests 2.34.2 documentation.
    Accessed 2026-11-28.
19. [Advanced Usage](https://requests.readthedocs.io/en/latest/user/advanced/).
    Requests contributors, Requests 2.34.2 documentation.
    Accessed 2026-11-28.
20. [User Guide](https://urllib3.readthedocs.io/en/stable/user-guide.html).
    urllib3 maintainers, urllib3 2.8.0 documentation.
    Accessed 2026-11-28.
21. [Utilities](https://urllib3.readthedocs.io/en/stable/reference/urllib3.util.html).
    urllib3 maintainers, urllib3 2.8.0 documentation.
    Accessed 2026-11-28.
22. [Niquests Documentation](https://niquests.readthedocs.io/en/latest/).
    Niquests project, release v3.21.3.
    Accessed 2026-11-28.
23. [Quickstart](https://niquests.readthedocs.io/en/latest/user/quickstart.html).
    Niquests project, release v3.21.3.
    Accessed 2026-11-28.
24. [Requests Compatibility Guide](https://www.python-httpx.org/compatibility/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
25. [Transports](https://www.python-httpx.org/advanced/transports/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
26. [Async Support](https://www.python-httpx.org/async/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
27. [Event Hooks](https://www.python-httpx.org/advanced/event-hooks/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
28. [urllib3.future README](https://raw.githubusercontent.com/jawah/urllib3.future/main/README.md).
    jawah, urllib3.future.
    Accessed 2026-11-28.
29. [Truststore](https://truststore.readthedocs.io/en/latest/).
    Seth Michael Larson and contributors, truststore 0.10.5 documentation.
    Accessed 2026-11-28.
30. [ssl: TLS/SSL wrapper for socket objects](https://docs.python.org/3/library/ssl.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
31. [RFC 1952: GZIP file format specification version 4.3](https://www.rfc-editor.org/rfc/rfc1952.txt).
    P.
    Deutsch, IETF, May 1996.
    Accessed 2026-11-28.
32. [zlib: Compression compatible with gzip](https://docs.python.org/3/library/zlib.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
33. [http.cookiejar: Cookie handling for HTTP clients](https://docs.python.org/3/library/http.cookiejar.html).
    Python Software Foundation, Python 3.15.2 documentation.
    Accessed 2026-11-28.
