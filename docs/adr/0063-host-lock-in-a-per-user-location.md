# ADR 0063: One Host Lock Per User and Machine, in the User's State Directory, Not in the Store

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

The cross-process host lock of [ADR 0033](0033-network-politeness.md) moves out of the store into a per-user location, so runs against different stores on one machine still coordinate.
Its files live in `$XDG_STATE_HOME/provsnap/host-locks/`, which is `~/.local/state/provsnap/host-locks/` by default, or in `~/Library/Application Support/provsnap/host-locks/` on macOS, and one setting overrides that directory.
Each file holds the earliest time at which the host's next request may start.
A process holds a host's lock only while it reads and updates that time, waits for the time outside the lock, and tries a held lock again every 50 milliseconds.
So runs that overlap share a host's rate, and no process holds one lock while it waits for another.
We moved the lock because two stores on one machine would each believe they held the host alone, while PubChem counts every request of a user, application, or organization against one limit.

## Context and Problem Statement

[ADR 0033](0033-network-politeness.md) set a rate limiter shared by every event loop and thread of a process.
To extend the limit across processes, it ruled that "One process at a time talks to a rate-limited host from a given store, through an advisory file lock".
Among its consequences it named the gap in that rule: "runs from different stores are not coordinated".
It asked whether two stores on one machine should share one lock directory, "so that the limit is per machine rather than per store", at "the cost of a global path outside the store".

A user can hold several stores.
The store is the directory `$PROVSNAP_HOME`, which defaults to the platform's user data directory ([ADR 0037](0037-store-and-catalog-consistency.md)), and a user who sets it per project, or a test that uses a fresh one, runs against another store.
PubChem asks "that any user, application, or organization not make more than 5 requests per second" ([PubChem, programmatic access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access)).
So two runs with two stores, each within provsnap's 4 requests a second ([ADR 0060](0060-pubchem-rate-and-throttling-status.md)), would together send PubChem up to 8 requests a second.

The limiter's state also lives inside one process.
The limiter keeps one time for each host, the earliest moment its next request may start ([ADR 0033](0033-network-politeness.md)), and a new process starts with none.
A time kept only in memory ends with its process, and with it any pause that a 503 or a Black status imposed ([ADR 0060](0060-pubchem-rate-and-throttling-status.md), [ADR 0064](0064-politeness-numbers.md)).

How long a process holds the lock matters too.
Under the rule of [ADR 0033](0033-network-politeness.md), a process holds a host's lock for as long as it talks to the host, so runs that overlap take turns rather than share the rate.
A run that talks to several hosts would then hold one host's lock while it waits for the lock of another, and two such runs that take their locks in different orders could each wait for the other without end.

Where such a lock may live is set by platform conventions:

- The XDG Base Directory Specification 0.8 defines `$XDG_STATE_HOME` as the base directory for "user-specific state files", by default `$HOME/.local/state` ([XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/)).
  It is for state that should persist across restarts of an application but is not important or portable enough for the data directory, such as "logs, history, recently used files".
- The same specification defines `$XDG_RUNTIME_DIR` for a user's runtime files that are not essential, and it must be owned by the user with mode 0700.
  It adds: "The lifetime of the directory MUST be bound to the user being logged in".
  When it is not set, applications fall back to a replacement directory and "print a warning message".
- The `platformdirs` library maps a user's state directory to `~/.local/state/<app>` on Linux and to `~/Library/Application Support/<app>` on macOS ([`platformdirs`, platforms](https://platformdirs.readthedocs.io/en/latest/platforms.html)).

Advisory file locks on Linux have known limits.
`flock(2)` "places advisory locks only", and a lock is released "when all such file descriptors have been closed".
Since Linux 2.6.12, NFS clients emulate `flock` with byte-range locks over the whole file ([`flock(2)`](https://man7.org/linux/man-pages/man2/flock.2.html)).

So the question this record answers is where the cross-process host lock lives, which processes it coordinates, and what its files hold.

## Decision Drivers

- Every provsnap process of one user on one machine that talks to a rate-limited host counts against one rate, whatever store it uses.
- The spacing of requests to a host, and any pause it imposed, does not end with the process that kept it.
- No process holds one host's lock while it waits for another, so runs that need several hosts cannot deadlock.
- The lock lives where only its user can write, and provsnap refuses a location that is not its user's own.
- A user can move the directory, without editing provsnap.
- The coordination works on Linux and on macOS, the two supported platforms ([ADR 0007](0007-supported-platforms-and-python-versions.md)).

## Prior Art and Market

Tools that coordinate processes of one user place their locks either in a per-user home of the tool or in a shared temporary location.

- **Cargo:** Rust's package manager locks its package and index caches to coordinate several of its processes that run at the same time ([Cargo source, `cache_lock.rs`](https://doc.rust-lang.org/stable/nightly-rustc/src/cargo/util/cache_lock.rs.html)).
  The files it locks, such as `.package-cache`, sit in the Cargo home, which is `$HOME/.cargo/` by default ([The Cargo Book, Cargo home](https://doc.rust-lang.org/cargo/guide/cargo-home.html)).
  So two `cargo` processes in two projects of one user coordinate through one per-user location.
- **PyrateLimiter:** Its SQLite bucket keeps rate state in a database file; a caller sets `use_file_lock=True` "to share one DB file across processes on a host", and a database path of `None` "uses a temp file" ([PyrateLimiter README, version 4.6.0](https://raw.githubusercontent.com/vutran1710/PyrateLimiter/v4.6.0/README.md)).
- **`platformdirs`:** It gives each application a per-user state directory on every platform, the same locations this record uses ([`platformdirs`, platforms](https://platformdirs.readthedocs.io/en/latest/platforms.html)).
- **OpenSSH:** The server's `StrictModes` checks "file modes and ownership of the user's files and home directory" before accepting a login, "because novices sometimes accidentally leave their directory or files world-writable", and it is on by default ([`sshd_config(5)`](https://man.openbsd.org/sshd_config)).

| Tool | Processes it coordinates | Where the lock lives | What the file holds |
| --- | --- | --- | --- |
| Cargo | Every `cargo` process of one user, across projects | The Cargo home, `$HOME/.cargo/` by default | A lock on the cache |
| PyrateLimiter, SQLite bucket | Processes on one host that share the database file | A temporary file by default, or a path the caller gives | The limiter's rate state |
| Provsnap, as [ADR 0033](0033-network-politeness.md) had it | Processes that share one store | The store | A lock only |
| Provsnap, this record | Every provsnap process of one user on one machine | The user's state directory | The earliest time of the host's next request |

None of the PubChem, RCSB, or ChEMBL clients that [ADR 0033](0033-network-politeness.md) compared documents a limit shared across processes.
The people who care are researchers who run several studies at once, often against separate stores, and the providers whose limits those runs share.

## Considered Options

1. A per-user lock in the user's state directory, which one setting overrides, whose files hold the earliest time of the host's next request (chosen).
2. The same lock in the XDG runtime directory.
3. The same lock in a per-user directory under `/tmp`.
4. The lock in the store, as [ADR 0033](0033-network-politeness.md) had it.
5. A per-user lock whose files hold nothing, only exclusion.
6. The per-user lock, held for as long as a process talks to the host.
7. Every lock that a run needs, taken at once in a sorted order.
8. A lock held for as long as a process talks to the host, but never while it waits for another lock.
9. A pause kept by the run that saw the response.
10. A count of open connections shared through the host lock's file.

Options 2 to 10 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
Moving the lock out of the store makes every provsnap process of one user on one machine count against one rate, which closes the gap that [ADR 0033](0033-network-politeness.md) named.
We chose the state directory, `$XDG_STATE_HOME`, and its macOS counterpart, the locations that `platformdirs` gives for a user's state.
The facts we had about the other locations are these: the runtime directory's lifetime is bound to the user's login and the variable may be unset, and `/tmp` is shared by every user of the machine.
Keeping the earliest time of the host's next request in the file lets that time outlive the process that wrote it.
Because a process holds the lock only while it reads and updates that time, and waits outside it, runs that overlap share a host's rate.
No process then holds one lock while waiting for another, so a deadlock from the order of locking cannot arise.

### Rules

- The cross-process host lock of [ADR 0033](0033-network-politeness.md) lives in a per-user location rather than inside the store, so runs against different stores on one machine still coordinate.
- Its files live in `$XDG_STATE_HOME/provsnap/host-locks/`, which is `~/.local/state/provsnap/host-locks/` when the variable is unset or empty, and in `~/Library/Application Support/provsnap/host-locks/` on macOS.
- One setting overrides that directory; its name is chosen with provsnap's other settings, when the engine and the command-line interface are built.
- Each file holds the earliest time at which the host's next request may start.
- Each file stands for one limit group, the hosts for which one operator states one limit ([ADR 0033](0033-network-politeness.md)), and is named for the group, so a host's lock, and the time it holds, are those of the host's group.
  A host that no policy lists forms a group of its own, whose file is named for its host and its port.
- The time in a file is a wall-clock time, in UTC.
- The bound on the time in a file is the longer of the longest pause that the policy allows, 300 seconds by default ([ADR 0064](0064-politeness-numbers.md)), and one interval of the reading process's own rate in force.
  A process waits for a time no further ahead than the bound.
  A time further ahead comes from a clock that was set back or from a damaged file, and the process reads it as no time, so it cannot stall a run.
- No process moves the time in a file more than the longest pause past the moment it writes it, whatever its own rate.
  So every time that a process writes lies within every reader's bound, and a pause reaches every run of the user.
  Each run keeps the end of its own interval in memory and admits no request before it, so a run slower than one request in the longest pause keeps its own rate.
- A process holds a host's lock only while it reads and updates that time, and it waits for the time outside the lock.
  Runs that overlap therefore share the host's rate instead of taking turns, which replaces the rule of [ADR 0033](0033-network-politeness.md) that one process at a time talks to a rate-limited host.
- No process holds one host's lock while it waits for another, so a deadlock from the order in which locks are taken cannot arise.
- A process that finds a host's lock held tries again every 50 milliseconds.
- A pause after a 503, a Black status, a 429, or a stated `Retry-After` moves the host's earliest next-request time in the file forward, so every run of the user on that machine waits it out ([ADR 0064](0064-politeness-numbers.md)).
  The halved rate after a pause stays with the run that saw the response.
- The lock shares a host's rate, not its cap on connections: each run keeps its own cap, so runs that overlap may hold more connections to a host than one run does, and the shared rate is the binding limit.
- Time spent waiting for the host lock does not count toward a request's deadline ([ADR 0064](0064-politeness-numbers.md)).
- A lock directory that is not the user's own, or that cannot be used, fails with `env.host_lock_unusable`, a store error, exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- The host lock is separate from the store's own lock, which runs share and `gc` takes alone ([ADR 0037](0037-store-and-catalog-consistency.md)), and from the file locks that our own development probes take.

### Consequences

- Good: runs against two stores on one machine no longer exceed a provider's limit together, which closes the part of the first risk of [ADR 0033](0033-network-politeness.md) that concerned provsnap with a second store.
- Good: the earliest time of a host's next request outlives the process that wrote it, so a later process can learn it.
- Good: runs that overlap share a host's rate, and a run that needs several hosts never holds one lock while it waits for another, so no deadlock from the order of locking can arise.
- Good: the hosts of one limit group share the group's file, so the user's runs keep to the group's rate together, whichever of its hosts they reach.
- Bad: the lock is a path outside the store, and a user's runs at one rate-limited host share its rate, so each runs slower while the others run, even when their projects are unrelated.
- Bad: a pause that one run draws, after a 503, a Black status, a 429, or a stated `Retry-After`, holds every run of the user at that host for its length.
- Bad: two users on one machine, such as a shared login node of a cluster, and two machines in one organization are not coordinated, so together they can still exceed PubChem's limit for an organization.
- Bad: a run slower than one request in the longest pause holds the user's other runs at its group for up to the longest pause after each of its requests.
- Neutral: a process that finds a lock held polls it every 50 milliseconds rather than blocking on it.
- Neutral: the lock coordinates only provsnap, so another tool on the same address still counts against the provider's limit without provsnap's knowledge, as [ADR 0033](0033-network-politeness.md) noted.
- Risk: connections are not capped across runs, so several runs that overlap may hold more connections to a host than the policy's cap for one run.
  The shared rate still bounds the requests they send, and our threat model records the extra connections as an accepted risk.
- Risk: a time that a later process reads could, if damaged, hold a run back.
  A time further ahead than the bound in the rules above is read as no time, so neither a damaged file nor a wall clock that was set back holds a run back for longer than that bound.
  A wall clock that was set forward can end a shared wait early.
- Risk: on NFS, `flock` is emulated with byte-range locks, and on macOS the lock is untested because no macOS CI runs ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
  A home directory on NFS, common on clusters, could lock across machines or not at all, depending on its mount.

### Confirmation

- The network and store milestones' tests check these rules, those settled after this record was accepted among them.
  `tests/unit/net/test_hostlock.py` checks the default directory and its override, and that a held lock refuses an update at once rather than waiting.
  It also checks that each group has one file named for it, an unlisted host's named for its host and its port, and that a file holds its time in UTC.
  `tests/unit/net/test_hostlock_processes.py` checks, with two processes that have different `$PROVSNAP_HOME` values, that they share one group's rate and that a pause that one writes holds the other.
  `tests/fault/test_client_processes.py` checks the same through the polite client and the fault server.
  `tests/unit/net/test_client_gates.py` checks that a held lock is tried again every 50 milliseconds, and `tests/unit/net/test_client_deadlines.py` that a wait for the lock does not count toward a deadline.
  `tests/unit/net/test_limiter.py` checks that a time further ahead than the bound is read as no time, that a slow rate's own interval widens the bound, and that no write passes the longest pause.
  `tests/unit/net/test_limiter_scenarios.py` checks that a slow run keeps its rate beside a fast one, and that a pause reaches a run at a slow rate.
  In `tests/fault/test_store_processes.py`, `test_two_runs_on_two_stores_admit_no_two_requests_within_one_interval` checks that the host lock is separate from the store's own lock.
  Its two runs each hold the lock of a store of their own and share one host-lock directory, and their merged admissions to one group are never closer than one interval.
- The network milestone, M2a, adds the lock and its tests.
  Two concurrent runs over the fault server, with two different `$PROVSNAP_HOME` values, keep their merged admissions to one group never closer than one interval of its rate.
  `tests/fault/test_client_processes.py` reads the admission times that the two processes record in their events, not the server's arrival log.
- The review of the milestone shows a run with the host-lock file unused and the stored time kept in each process's memory, so that each process keeps a group's time to itself.
  The two-process tests of `tests/unit/net/test_hostlock_processes.py` and `tests/fault/test_client_processes.py` fail under it.
- A unit test expects `env.host_lock_unusable` for a lock directory that is not the user's own.

## Pros and Cons of the Options

### A Lock in the User's State Directory That Holds a Time

The rules above.

- Good, because every provsnap process of one user on one machine shares one rate for each host.
- Good, because a lock held only to read and update the time cannot deadlock runs that need several hosts.
- Good, because the location is the platform's place for a user's state, which `platformdirs` gives on Linux and macOS alike.
- Good, because the time in each file outlives the process that wrote it.
- Bad, because it adds a global path outside the store, and a stored time that every later process must trust.

### The Lock in the XDG Runtime Directory

Place the files of the same lock in `$XDG_RUNTIME_DIR`, the XDG directory for a user's runtime files.

- Good, because the specification requires that directory to be the user's own, with mode 0700.
- Bad, because its lifetime is bound to the user's login, and when the variable is unset an application must fall back to another directory and warn.
- Neutral, because macOS has no counterpart in the XDG specification.

### A Per-User Directory Under `/tmp`

Place the files of the lock in a directory named for the user under `/tmp`.

- Good, because `/tmp` exists on every Linux and macOS machine.
- Bad, because `/tmp` is shared by every user of the machine, so another user could create the directory first, and provsnap would have to refuse it or trust it.

### The Lock in the Store

Keep the rule of [ADR 0033](0033-network-politeness.md): one process per rate-limited host and store.

- Good, because the lock lives with the data it serves, and needs no other path.
- Bad, because runs with two stores on one machine each hold the host alone, and together can exceed the provider's limit.

### A Per-User Lock Whose Files Hold Nothing

Move the lock to the user's state directory, with empty files that only exclude.

- Good, because the files hold no time that could be damaged or misread.
- Bad, because the limiter's time, and any pause, would end with the process that kept them, so the next process could send its first request sooner than one interval after the last one.

### The Per-User Lock, Held While a Process Talks to the Host

Keep the lock in the user's state directory, but let a process hold it for as long as it talks to the host, as the rule of [ADR 0033](0033-network-politeness.md) reads.

- Good, because it keeps the rule of [ADR 0033](0033-network-politeness.md) that one process at a time talks to a rate-limited host.
- Bad, because runs that overlap would take turns at the host instead of sharing its rate.
- Bad, because a run that needs several hosts would hold one lock while it waits for another, so two runs that take their locks in different orders could wait for each other without end.

### Every Lock, Taken at Once in a Sorted Order

A run takes the lock of every host it needs before it starts, always in the same order, and holds them while it runs.

- Good, because taking locks in one order also rules out a deadlock.
- Bad, because a run would hold every host it needs for its whole length, so runs that overlap would take turns rather than share each host's rate.

### A Long-Held Lock, Never Held While Waiting for Another

A process holds a host's lock while it talks to the host, and lets it go before it waits for another host's lock.

- Good, because one process at a time talks to each host, and no process waits while holding a lock.
- Bad, because runs that overlap would still take turns at each host, and a run that needs two hosts could not talk to both at once.

### A Pause Kept by the Run That Saw It

A pause holds only the run whose request drew it, and the file is not changed.

- Good, because one run's throttling would not slow the user's other runs.
- Bad, because the user's other runs would keep sending to a host that had just asked for a pause, while PubChem counts every request of a user, application, or organization against one limit.

### A Shared Count of Connections

The host lock's file also holds the number of connections that the user's runs have open to the host, so that together they keep to one run's cap.

- Good, because runs that overlap would hold no more connections to a host than one run does.
- Bad, because every run would update the shared count as connections open and close, more state in a file that every run must trust, while the shared rate already bounds the requests that the runs send.

## Open Questions and Further Research

The rulings behind this record fix the lock's location, its override, what its files hold, how long a process holds the lock, how a waiting process retries, and that a pause is shared through the file.
Three questions open when this record was accepted were settled afterward, and the rules above now answer them: what a file stands for, which clock its time is kept on, and how far ahead that time is trusted.
The points below are not settled and wait for decisions of their own.

- Should the lock also coordinate users on one machine, such as a shared login node?
  It would need a directory that every user can write, which brings back the tampering that a per-user directory avoids (research priority: low).
- How does the lock behave when the state directory is on NFS, as home directories often are on clusters?
  A test on a real NFS mount, with processes on one machine and on two, would tell whether the lock coordinates them (research priority: medium).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, which is why this record replaces the store-scoped lock of ADR 0033, and its rule of one process at a time, without editing it.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): Linux and macOS, with macOS supported and untested.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for an unusable lock directory.
- [ADR 0033](0033-network-politeness.md): the rate limiter and the cross-process lock whose location this record changes, and the open question on two stores that it settles.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store and its own lock, which stay as they were.
- [ADR 0060](0060-pubchem-rate-and-throttling-status.md): PubChem's rate and pauses, which the time in a file records.
- [ADR 0064](0064-politeness-numbers.md): the pause lengths, the longest of which caps every time written to a file and is the least that the bound on reading one can be, and the deadline, which does not count a wait for the lock.

## References

1. [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/).
   freedesktop.org, version 0.8, 2021-05-08.
   Accessed 2026-11-30.
2. [Platform details](https://platformdirs.readthedocs.io/en/latest/platforms.html).
   `platformdirs` documentation, latest.
   Accessed 2026-11-30.
3. [flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html).
   The Linux man-pages project.
   Accessed 2026-11-30.
4. [Programmatic Access](https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access).
   PubChem, NCBI, last updated 2025-05-19.
   Accessed 2026-11-28.
5. [`cache_lock.rs`](https://doc.rust-lang.org/stable/nightly-rustc/src/cargo/util/cache_lock.rs.html).
   The Cargo project, source of the stable release.
   Accessed 2026-11-30.
6. [Cargo Home](https://doc.rust-lang.org/cargo/guide/cargo-home.html).
   The Cargo Book.
   Accessed 2026-11-30.
7. [PyrateLimiter README](https://raw.githubusercontent.com/vutran1710/PyrateLimiter/v4.6.0/README.md).
   vutran1710 and contributors, version 4.6.0.
   Accessed 2026-11-30.
8. [sshd_config(5)](https://man.openbsd.org/sshd_config).
   OpenBSD manual pages.
   Accessed 2026-11-30.
