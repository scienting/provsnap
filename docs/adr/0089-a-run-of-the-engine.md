# ADR 0089: A Run of the Engine Composes One Client, One Journal, and One Store, Takes Its Settings from the Environment, and Checks Every Plan Against Its Ceilings Before the First Planned Request

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

A `lock` run of the engine milestone, M3a, composes one HTTP transport, one routing transport over it, one network client, one journal, and one store, and gives each adapter a context bound to that adapter's own hosts.
Before the first planned request is sent, the planner counts every adapter's planned requests per host, with the reads that planning has already sent there, and each plan's declared file bytes, and refuses a plan over a ceiling with exit 2.
At run time every request sent counts toward its host's ceiling, and the request past it fails with exit 6.
The settings come from the environment, and one usage code, `env.setting_unusable`, exit 2, covers a proxy variable, a CA file, and a contact that cannot be used, naming the setting and never its value.
Every request's deadline starts when the request is admitted to its host: 120 seconds for an API request, and for a file download a deadline that grows with its declared size.
The usage code, the ceilings, and the deadline's start transcribe decisions we have made.
The composition of the run and its steps, the settings' names, what makes the contact and the shared-store setting unusable, and the rule that no setting enters the lock are proposed.
So are the planner's checks, with the code `plan.over_ceiling` and the refusal of a URL planned twice, what the byte ceiling counts, where the ceilings come from, and the flags that set them.
So are the file deadline, the 64 MiB cap on a file that a recipe names, the bound on the memory that reads hold, and a failed download ending the run.
So are the four network rules that change nothing here, the run's outcome, and the order in which an interrupted run closes.
None of these is approved yet, and we approve or change them with the engine milestone's batch of records.
We chose this because one client per journal keeps the journal's events in one sequence, and because a ceiling helps a provider only if it holds before the provider sees a request.

## Context and Problem Statement

The network milestone, M2a, built the transport, the client, the rate limiter, and the run-time count of requests against a ceiling.
The store milestone, M2b, built the store, the catalog, the journal, and the snapshot writer.
No code composed them into a run, and the records that built them left five points to the engine milestone.

- **How many clients a run has.**
  [ADR 0079](0079-run-journal-file.md) proposes one network client per journal, and says that "The engine composes one client per run, which can serve every host the run needs".
  [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) gives each adapter a transport "already bound to the adapter's declared hosts".
  So one client must serve every adapter of a run, while each adapter reaches only its own hosts.
  The engine milestone also ships a fixture adapter whose files are served inside the process ([ADR 0085](0085-fixture-adapter.md)), and its requests must pass the same client, journal, ceilings, and store as a provider's.
- **Where the ceilings come from.**
  [ADR 0062](0062-request-and-byte-ceilings.md) bounds every plan by a request ceiling for each host and a ceiling on "the total bytes it downloads", which flags raise, and says that "the engine, M3a, sets each ceiling and builds the planner's refusal".
  It sets each host's defaults "with each adapter's milestone", but a third-party adapter has no milestone.
  It also leaves open how the byte ceiling counts a file whose size is unknown.
- **How long a request may take.**
  [ADR 0064](0064-politeness-numbers.md) gives an API request a deadline of 120 seconds from its admission to the host, and "sets no default deadline for a file download".
  The files that a run downloads range from the fixture's small files to a ChEMBL release archive of 5,764,252,857 bytes ([ADR 0062](0062-request-and-byte-ceilings.md)), so one fixed number fits neither end.
- **What the settings are called, and how an unusable one fails.**
  [ADR 0034](0034-user-agent-with-a-contact-address.md) lets a user replace the contact "through configuration or an environment variable".
  [ADR 0032](0032-httpx2-behind-one-transport-module.md) adds "a provsnap setting" for an extra CA bundle, [ADR 0063](0063-host-lock-in-a-per-user-location.md) has "one setting" override the host-lock directory and leaves "its name" to this milestone, and [ADR 0073](0073-store-permissions-temporaries-and-modes.md) gives a store declared shared its own modes.
  The network milestone made a CA file or a proxy value that cannot be used a plain usage error, and [ADR 0071](0071-transport-resolves-proxies.md) leaves the code of an unusable proxy value open.
- **What marks a run's outcome.**
  [ADR 0079](0079-run-journal-file.md) ends a journal with the client's closing event, and asks whether the engine milestone adds lines of its own, "such as the run's outcome".

The threat model that we approved adds two inputs that a run reads.
The recipe's files are opened by walking each path component from the recipe's directory without following a link, and only regular files under a size cap are read.
A lock is at most 64 MiB, which the lock specification's section "Strict Reading" fixes.

So the question this record answers is how one run composes its parts, where its settings and ceilings come from, how long each request may take, and how a run's outcome is known.

## Decision Drivers

- Every request of a run passes the same rate limiter, ceilings, journal, and store, whichever adapter planned it, the fixture's included.
- An adapter reaches only the hosts it declared, even though the run has one client.
- A plan that is too large is refused before any planned request reaches a provider, for a plugin as for a built-in adapter.
- A busy host slows a run but never fails it, and a stalled download still ends.
- A setting that cannot be used fails before the run starts, with a code the user can act on, and never echoes its value.
- No setting changes the lock: two users who set different contacts get the same snapshot ID.
- Every number has one place in the product, and a test that needs a smaller one passes its own.

## Prior Art and Market

Package managers and download tools read their settings from the environment, from files, or both, and set deadlines per request rather than per run.

- **The Twelve-Factor App** says that an application keeps its configuration in environment variables, each a control independent of the others.
  It warns that a configuration file is easy to commit to a repository by mistake ([The Twelve-Factor App, configuration](https://12factor.net/config)).
- **`pip`** sets any option "with environment variables using the format `PIP_<UPPER_LONG_NAME>`", reads configuration files at three levels, and "Command line options override environment variables, which override the values in a configuration file" ([pip, configuration](https://pip.pypa.io/en/stable/topics/configuration/)).
- **Cargo** "can also be configured through environment variables in addition to the TOML configuration files", and "Environment variables will take precedence over TOML configuration files".
  Its `http.timeout`, 30 seconds by default, "Sets the timeout for each HTTP request, in seconds".
  Under `http.low-speed-limit`, a connection whose average speed stays below a number of bytes a second for `http.timeout` seconds "is considered too slow and Cargo will abort and retry" ([Cargo, configuration](https://doc.rust-lang.org/cargo/reference/config.html)).
- **`uv`** reads `UV_HTTP_TIMEOUT`, a "Timeout (in seconds) for HTTP reads", 30 seconds by default, and `SSL_CERT_FILE`, a "Path to a CA certificate bundle file for TLS connections" ([`uv`, environment variables](https://docs.astral.sh/uv/reference/environment/)).
- **`curl`** 8.24.0 has `--max-time`, "the maximum time in seconds that you allow each transfer to take", and aborts a transfer that "runs slower than speed-limit bytes per second during a speed-time period" ([`curl` man page](https://curl.se/docs/manpage.html)).
  Its `--max-filesize` bounds one file.
- **GNU Wget** 1.25.0 has `--quota` for "automatic retrievals", but "quota will never affect downloading a single file", and "The quota is checked only at the end of each downloaded file" ([GNU Wget manual](https://www.gnu.org/software/wget/manual/wget.html)).
- **HTTPX**, the library family behind provsnap's transport, recommends a `Client` instance "If you do anything more than experimentation, one-off scripts, or prototypes".
  A client "will reuse the underlying TCP connection, instead of recreating one for every single request" ([HTTPX, clients](https://www.python-httpx.org/advanced/clients/)).

| Tool | Settings, in the pages we read | Time limit of a transfer | Bound on what is fetched |
| --- | --- | --- | --- |
| `pip` | Flags over the environment over three levels of configuration file | Not covered by the page we read | Not covered by the page we read |
| Cargo | The environment over configuration files | 30 seconds per request, and a floor on average speed | Not covered by the page we read |
| `uv` | Environment variables, `SSL_CERT_FILE` among them | 30 seconds for HTTP reads | Not covered by the page we read |
| `curl` 8.24.0 | Flags | `--max-time` per transfer, and a floor on speed over a period | `--max-filesize` per file |
| GNU Wget 1.25.0 | Flags | Not covered by the parts we read | `--quota`, checked after each file, never for a single file |
| Provsnap | The environment only | 120 seconds for an API request; 600 seconds plus 1 second per 256 KiB declared for a file; each from admission | A request ceiling per host and a byte ceiling per adapter's plan, checked before the first planned request |

Provsnap's file deadline grows with the declared size, as the speed floors of Cargo and `curl` let a large transfer run longer.
But it is fixed before the request is sent, from the size that the plan declares, so the longest wait of each download is known in advance.
Its bound on a run is checked before any planned request, where the quota of Wget is checked after each file.
The people who care are the providers, whom a plan over its ceiling never reaches, and continuous-integration users, who set the environment once for every run.
So do users behind a proxy that inspects TLS, who need a clear error when their CA file is wrong.

## Considered Options

1. One transport, one client, one journal, and one store per run; settings from the environment only; ceilings declared by each adapter and set for a run by flags; the file deadline scaled by declared size (chosen).
2. One client per adapter.
3. Settings from the environment and a configuration file.
4. One engine-wide default ceiling for every host whose adapter's milestone set none.
5. One fixed deadline for every file download.

Options 2 to 5 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
One client serves every adapter, so the journal's events form one sequence, as [ADR 0079](0079-run-journal-file.md) proposes, and every request passes the same limiter, ceilings, and store.
The context of each adapter refuses a URL outside that adapter's hosts before it reaches the client, so one client does not widen any adapter's reach.
A routing transport sends the fixture's origin to the fixture's server inside the process and every other origin to the HTTP transport, so the fixture exercises the whole network half of the engine without a socket.
The environment alone is the smallest surface that meets the contact, the CA bundle, the host locks, and the shared store, and a file can come later without renaming a setting.
A declaration is the one place where every adapter, a plugin included, can state its hosts' ceilings.
A flag lets a user set a ceiling for one run, both to raise it, as [ADR 0062](0062-request-and-byte-ceilings.md) requires, and to lower it to test a refusal.
A file deadline that grows with the declared size bounds a stalled download of any size and fails no file that moves at a modest rate.

### Rules

#### Rules We Have Decided

- **The ceilings** are those of [ADR 0062](0062-request-and-byte-ceilings.md).
  Every plan is bounded by a request ceiling for each host and a ceiling on the total bytes it downloads.
  The planner refuses a plan over a ceiling before the planned requests are sent, after only the reads that planning needs, as a refused plan, exit 2.
  At run time every request sent counts toward its host's ceiling, retries and redirect hops included, and the request that would pass it is not sent and fails with `net.ceiling_exceeded`, an upstream error, exit 6.
  The engine milestone sets each ceiling and builds the planner's refusal; the defaults for the hosts of the RCSB PDB, PubChem, and ChEMBL come with their adapters' milestones.
- **The deadline's start** is that of [ADR 0064](0064-politeness-numbers.md): a request's deadline starts when it is admitted to its host.
  The waits for the host lock, for a rate slot, and in a pause do not count, so a busy host slows a run but never fails it.
  An API request's deadline is 120 seconds.
- **The host-lock directory** is `$XDG_STATE_HOME/provsnap/host-locks/` on Linux and `~/Library/Application Support/provsnap/host-locks/` on macOS, and one setting overrides it ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
- **A setting that cannot be used.**
  A proxy variable, a CA file (`SSL_CERT_FILE`, a file in `SSL_CERT_DIR`, or provsnap's added CA bundle), or a contact that cannot be used fails with one usage code, `env.setting_unusable`, exit 2.
  Its message names the setting and never its value.
  This replaces the plain usage error that the network milestone raised for a CA file or a proxy value, and it answers the open question of [ADR 0071](0071-transport-resolves-proxies.md) on the code of an unusable proxy value.
  A download that delivers no file keeps the plain upstream error that carries the status, with no code of its own.
- **Each adapter reaches only its own hosts**: its context holds a transport bound to the adapter's declared hosts ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)), and a URL outside them fails with `net.url_not_allowed`.
- **No URL comes from a lock, a recipe, or a file.**
  Every URL that reaches the client comes from an adapter's plan or method, and a URL in a lock's `context` is never fetched.
- **JSON that the engine parses from a response** passes the core's nesting guard, so a nesting too deep is a typed error, never a `RecursionError`.
- **The recipe and its files** are opened by walking each path component from the recipe's directory without following a link.
  Each opened file is checked to be a regular file under the size cap before any byte is read, as the threat model we approved requires.
- **Interrupts.**
  The engine runs through the bridge of [ADR 0009](0009-anyio-for-concurrency.md), which cancels the run on a `KeyboardInterrupt`, waits a bounded time for its cleanup, and raises the interrupt again.
  Every worker-thread call is short or polls for cancellation, and cleanup runs in shielded scopes with timeouts.
  A partial download that a later run could resume is kept when a run ends by an error or an interrupt, and every other temporary file is removed ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
- **A successful run's journal** is linked from its snapshot's directory ([ADR 0079](0079-run-journal-file.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **One run, one of each.**
  A run composes one HTTP transport built from the settings, one routing transport, one network client over it, one journal, and one store.
  The routing transport sends the fixture adapter's origin to the fixture's server inside the process and every other origin to the HTTP transport.
  The client is bound to the union of the origins that the run's adapters declare, and its sink is the run's journal, which follows the rule of one client per journal that [ADR 0079](0079-run-journal-file.md) proposes.
  Each adapter gets one context over that client, bound to the adapter's own hosts.
  The client is closed before the store, inside the store's run.
- **The steps of a run**, in order:
    - The engine reads the recipe and its files, finds each source's adapter, and normalizes the recipe.
    - It reads the shipped license registry ([ADR 0091](0091-shipped-license-registry.md)) and opens the store's run.
    - Each adapter resolves its release and plans, and the planner checks the plans.
    - The store checks the declared bytes against free space ([ADR 0076](0076-disk-space-before-and-during-a-run.md)).
    - Each adapter fetches and normalizes.
    - The engine builds the tables, assembles the lock, reads it back, and hands it to the snapshot writer ([ADR 0082](0082-how-writers-build-a-lock.md)).
    - It writes the lock to the user's output path last.
- **The planner's checks.**
  After only the reads that planning needs, `resolve` and what `plan` reads, the core counts the run's planned requests per origin, by the origins that the engine computes with its URL rules, and the declared bytes of its file downloads.
  A plan over any ceiling fails with `plan.over_ceiling`, exit 2, naming each host over its ceiling with its count and ceiling, or the bytes and their ceiling ([ADR 0090](0090-command-line-interface-and-python-api.md) lists the code).
  The core also refuses plans that request one URL twice in a run, which is the adapter's defect, so that one request is never opened twice.
  The client also gets each host's ceiling, so that the request past it fails at run time as [ADR 0062](0062-request-and-byte-ceilings.md) requires.
- **What the byte ceiling counts.**
  The byte ceiling counts the declared sizes of file downloads, the same sizes that the free-space check sums.
  An API response counts toward its host's request ceiling only, under the response caps of [ADR 0064](0064-politeness-numbers.md).
  A file of unknown size counts zero at planning; the fixture declares every size, and an adapter that declares an unknown size is a matter for the RCSB adapter's record.
- **Where the ceilings come from.**
  Each adapter declares its hosts' request ceilings and its byte ceiling ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)), and the contract suite fails an adapter that lacks one.
  The fixture adapter's are 100 requests for its host and 64 MiB a run ([ADR 0085](0085-fixture-adapter.md)).
  `lock` takes `--max-requests HOST=COUNT`, which may repeat, and `--max-bytes BYTES`, each setting a ceiling for that run, above or below the adapter's.
- **The deadlines.**
  Every API request carries the policy's API deadline, 120 seconds.
  Every file download carries a deadline of 600 seconds plus one second for every 256 KiB of its declared size, and 3,600 seconds when its size is unknown.
  The numbers are kept in one place, and the RCSB adapter's milestone revisits them with measured sizes.
- **The settings** come from the environment only; there is no configuration file in the engine milestone.
  The engine reads them from a mapping that its caller passes, never from `os.environ` directly, and checks each before the run starts.
  The names are these:
    - `PROVSNAP_CONTACT`, the contact in the User-Agent ([ADR 0034](0034-user-agent-with-a-contact-address.md)).
    - `PROVSNAP_CA_BUNDLE`, an extra CA bundle ([ADR 0032](0032-httpx2-behind-one-transport-module.md)).
    - `PROVSNAP_HOST_LOCKS`, the host-lock directory ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
    - `PROVSNAP_STORE_SHARED`, which declares the store shared ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)) when it is `1`, and not when it is unset or `0`.
    - `$PROVSNAP_HOME` keeps the meaning that [ADR 0078](0078-store-paths-location-and-run-id.md) gives it.
- **What makes the contact and the shared-store setting unusable.**
  A contact cannot be used when it breaks the contact's grammar.
  A value of `PROVSNAP_STORE_SHARED` other than `0` or `1` cannot be used either, and fails with `env.setting_unusable`, as the settings of the decided rule do.
- **No setting enters the lock.**
  The journal's opening event records the contact sent and the trust source, as the network milestone built it.
- **A file that a recipe names** is at most 64 MiB, the recipe's own cap: every ID that the file holds enters the lock's selection, and a lock is at most 64 MiB, so a larger file could never yield a lock.
- **Memory held by reads.**
  One API read holds at most 64 MiB as served and twice 256 MiB decoded, the caps of [ADR 0064](0064-politeness-numbers.md), and the default `fetch` reads one response at a time ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)), so one adapter's reads hold at most about 576 MiB at once.
- **A failed download ends the run**, since the default `fetch` stops at its first failure; at most one download that ended without a promotion holds its descriptors until the run closes.
- **Four rules of the network milestone change nothing here.**
  A condition that provsnap raises on its own declaration cannot enter a group of errors with its family's rank.
  The engine turns any condition that the read-back of its own lock raises into an internal error at once, and the snapshot writer's refusal already is one ([ADR 0082](0082-how-writers-build-a-lock.md)).
  One limit group never meets two policies in one process, because the engine milestone sets no rate.
  No child process inherits a blocked interrupt signal, because the engine milestone starts none.
  And no rate that the engine milestone ships is slower than one request in the longest pause, 300 seconds, so the rules of [ADR 0063](0063-host-lock-in-a-per-user-location.md) for a run slower than that never apply.
- **The run's outcome is not a line of the journal.**
  The client's closing event stays the journal's last line, and a run succeeded when its snapshot links its journal.
  This closes the open question of [ADR 0079](0079-run-journal-file.md) on lines of the engine's own, and leaves the journal's format version as it is.
- **An interrupted run** closes the client, then the journal with its closing event, then the store, within the bridge's grace, and writes no output file.

### Consequences

- Good: every request of a run, the fixture's included, passes one limiter, one set of ceilings, one journal, and one store, so the fixture tests the whole network half of the engine before any provider's adapter exists.
- Good: a plan over a ceiling is refused before a provider sees any planned request, for a plugin as for a built-in adapter, because every adapter declares its ceilings.
- Good: a user who sets a bad contact, CA file, proxy, or shared-store value learns which setting is wrong, with exit 2, before the run starts, and no output shows the value.
- Good: two users with different settings get the same snapshot ID, since no setting enters the lock.
- Bad: the environment is the only way to set the contact, the CA bundle, the host locks, and the shared store until a configuration file arrives, which [ADR 0034](0034-user-agent-with-a-contact-address.md) allows but this milestone does not build.
- Bad: the byte ceiling counts nothing for a file of unknown size, so an adapter that cannot declare sizes is bounded only by the request ceiling and the run-time checks of free space.
- Bad: a file that moves slower than about 256 KiB a second after its first ten minutes fails at its deadline, and the user must run again.
- Bad: the journal of a failed run does not say how the run ended; the tool's output does, and a run succeeded only when its snapshot links its journal.
- Neutral: one client per run means that a later milestone that needs a second client must change the journal's form, which [ADR 0079](0079-run-journal-file.md) names as the cost.
- Risk: a declared ceiling set too high by a plugin's author lets a large plan through; the run-time count still holds the run to the ceiling it declared, and the flag can lower it.
- Risk: the file deadline's numbers are not measured; the RCSB adapter's milestone measures real sizes and rates and revisits them, and failures with `net.deadline_exceeded` on ordinary files are how we would notice.

### Confirmation

The engine milestone's tests check these rules on `dev`, those proposed for approval among them.

- `tests/unit/engine/test_locking.py` is to check these:
    - The fixture's plan over a lowered ceiling exits 2 with `plan.over_ceiling` and sends no planned request, the journal showing only the planning reads.
    - The flag raises the ceiling, and the same run passes.
    - A test adapter's plan with one URL twice is refused before any planned request.
    - A fixture run's journal holds one opening event.
- The client's refusal of the request past its ceiling, exit 6, is checked by the network milestone's tests, and the engine milestone adds a run that reaches it.
- No test checks the refusal from a lock yet, because no command of the engine milestone plans from a lock; the PubChem API milestone adds it with `sync`.
- `tests/unit/engine/test_context.py` is to check that an adapter's context refuses another adapter's host with `net.url_not_allowed`, and `tests/unit/engine/test_routing.py` that the routing transport sends each origin where this record says.
- `tests/unit/engine/test_settings.py` is to check that each setting is honored, and that each invalid one exits 2 with `env.setting_unusable`, naming the setting, with a planted value absent from every output.
  The network milestone's tests that asserted the plain usage error for a CA file or a proxy are to assert the new code.
- A test is to give `verify` a lock whose `context` names a URL that a test server watches, and check that the server sees no request; another is to check that a deeply nested fixture response fails with `canonical.nesting_too_deep` and exit 6.
- `tests/fault/test_engine_interrupt.py` is to send an interrupt to `lock` in a child process on Python 3.12 and 3.15 and check exit 130, the journal's closing event, no promoted partial, no output file, and no surviving thread.
- The milestone's review package shows the tests failing with each control disabled: the planner's check removed, the context handing an adapter the client unbound, and the command-line tool running the engine without the bridge.

## Pros and Cons of the Options

### One of Each Per Run, Settings from the Environment, Declared Ceilings, and a Scaled File Deadline

The rules above.

- Good, because every request passes one limiter, one journal, and one store, and each adapter still reaches only its own hosts.
- Good, because every adapter, a plugin included, can state its ceilings.
- Good, because a stalled download of any size ends, and a slow one that keeps moving does not fail early.
- Bad, because there is no configuration file yet.

### One Client Per Adapter

Each adapter gets a client of its own, bound to its hosts.

- Good, because an adapter's binding would be the client's own.
- Bad, because two clients in one journal number their events alone, so their lines could not be told apart, against the rule of one client per journal that [ADR 0079](0079-run-journal-file.md) proposes.

### The Environment and a Configuration File

The same settings, also read from a TOML file under `$XDG_CONFIG_HOME/provsnap/`.

- Good, because [ADR 0034](0034-user-agent-with-a-contact-address.md) mentions configuration, and a file suits users who run provsnap by hand.
- Bad, because a file is one more untrusted input to read safely and to rank against the environment, and none of the four settings needs one now.

### One Engine-Wide Default Ceiling

One default for every host whose adapter's milestone set none.

- Good, because it is simpler, and an adapter needs no declaration of ceilings.
- Bad, because a plugin's host would get a number that no one measured for it, where [ADR 0062](0062-request-and-byte-ceilings.md) sets each host's defaults with its adapter.

### One Fixed Deadline for Every File

One deadline, such as an hour, for every file download.

- Good, because it is one number.
- Bad, because a large file on a slow mirror would fail, while a stalled small file would wait the whole hour.

## Open Questions and Further Research

- Are 600 seconds plus one second per 256 KiB the right file deadline?
  The RCSB adapter's milestone measures the sizes and transfer rates of real files, and the ChEMBL milestone those of its archive, and either may change the numbers (research priority: medium).
- How should the byte ceiling count a file of unknown size, at planning and at run time?
  [ADR 0062](0062-request-and-byte-ceilings.md) leaves run-time counting open, and the RCSB adapter's record must decide for hosts that send no length (research priority: medium).
- Do users want a configuration file for these settings, and how should it rank against the environment?
  Early users of the released tool would tell us; the orders of `pip` and Cargo, with the environment above a file, are the likely model (research priority: low).
- Should one adapter fetch several files at once?
  The default `fetch` reads one at a time; a large selection of the RCSB PDB may need concurrency within the client's caps, which the RCSB adapter's milestone would measure (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0009](0009-anyio-for-concurrency.md): the bridge that runs the engine and cancels it on an interrupt.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): each adapter's transport bound to its declared hosts.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the extra CA bundle, named here.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the contact that a user replaces, named here.
- [ADR 0062](0062-request-and-byte-ceilings.md): the request and byte ceilings that this record sets and checks.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the host-lock directory and the one setting that overrides it.
- [ADR 0064](0064-politeness-numbers.md): the API deadline, its start, and the response caps.
- [ADR 0071](0071-transport-resolves-proxies.md): the proxy variables, whose unusable value now has its code.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the modes of a store declared shared.
- [ADR 0076](0076-disk-space-before-and-during-a-run.md): the check of declared bytes against free space before the first request.
- [ADR 0079](0079-run-journal-file.md): one client per journal, the journal's closing event, and the open question on the engine's own lines, which this record closes.
- [ADR 0082](0082-how-writers-build-a-lock.md): the snapshot writer that the run hands its lock.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): the declarations that carry each adapter's ceilings, and the default `fetch`.
- [ADR 0085](0085-fixture-adapter.md): the fixture adapter, its server, and its ceilings.
- [ADR 0090](0090-command-line-interface-and-python-api.md): the commands that start a run, their flags, and the error codes.
- [ADR 0091](0091-shipped-license-registry.md): the registry that a run loads.

## References

1. [The Twelve-Factor App: Config](https://12factor.net/config).
   Adam Wiggins.
   Accessed 2026-12-07.
2. [Configuration](https://pip.pypa.io/en/stable/topics/configuration/).
   The pip developers, pip documentation v26.3.
   Accessed 2026-12-07.
3. [Configuration](https://doc.rust-lang.org/cargo/reference/config.html).
   The Cargo Book, Rust project.
   Accessed 2026-12-07.
4. [Environment variables](https://docs.astral.sh/uv/reference/environment/).
   Astral, uv documentation.
   Accessed 2026-12-07.
5. [`curl` man page](https://curl.se/docs/manpage.html).
   The `curl` project, `curl` 8.24.0.
   Accessed 2026-12-07.
6. [GNU Wget 1.25.0 Manual](https://www.gnu.org/software/wget/manual/wget.html).
   Free Software Foundation.
   Accessed 2026-12-07.
7. [Clients](https://www.python-httpx.org/advanced/clients/).
   Encode, HTTPX documentation.
   Accessed 2026-12-07.
