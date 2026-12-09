# ADR 0013: Exit Codes and the Error Model

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Every provsnap command exits with one of nine codes, 0 to 7 and 130 for an interrupt, and every failure is a typed exception under one root that carries a stable string code.
An integrity failure exits 4 and drift exits 5, so neither can be mistaken for a crash, which exits 1.
The condition of a data rejection under the lock specification says what was wrong, and the exit code says whose input it was: the user's (2), the upstream source's (6), the store's (4), or provsnap's own (1).
Seventeen conditions have a fixed code, and a defect in what provsnap ships or builds always exits 1.
We chose this model because a code is useful to CI only if nothing else produces it.

## Context and Problem Statement

Exit codes are part of the command-line contract of provsnap, so that `verify` and `licenses` can gate a CI job.
A code is useful to CI only if nothing else produces it.
Our first design gave code 1 to a hash mismatch, while Python and `typer` already exit with 1 for any uncaught exception, `typer.Abort()`, `MemoryError`, and an import error before `main`.
The [Python documentation](https://docs.python.org/3/library/sys.html) records the convention behind that code: on UNIX, programs "generally use 2 for command line syntax errors and 1 for all other kinds of errors".
A CI job that gates on `verify` could then not tell tampered data from a crash.
That design also had no code for drift, which `sync` must report instead of failing, and none for local failures such as a full disk.

One condition can also come from different origins.
Bytes that fail to decode may be a corrupt blob in the store, a bad response from upstream, or a malformed file from the user.
Upstream failures can arrive in awkward shapes: in one of our probes, the ChEMBL status endpoint returned HTTP 500 with a 19 KB HTML page, then 200 about a minute later.

## Decision Drivers

- No expected outcome may share an exit code with a crash; only a defect in provsnap exits 1.
- An integrity failure and expected drift must have different codes.
- Each code must tell a script whose input to blame: the user's, the upstream source's, the store's, or provsnap's.
- The shell's own conventions for signals must hold, so an interrupt reads as an interrupt.
- The error a script matches on must be a stable code, never message text.
- The Python API must give the same information as the exit code, through typed exceptions.

## Prior Art and Market

The shell sets the outer limits.
[POSIX.1-2024](https://pubs.opengroup.org/onlinepubs/9799919799/utilities/V3_chap02.html) reserves 127 for a command not found and 126 for one found but not executable, and says that a command killed by a signal gets "an exit status greater than 128".
[Bash](https://www.gnu.org/software/bash/manual/html_node/Exit-Status.html) uses "the value 128+N", so an interrupt by `SIGINT`, signal 2, reads as 130.
Since Python 3.8, an uncaught `KeyboardInterrupt` makes the process exit "via a SIGINT signal or with the correct exit code such that the calling process can detect that it died due to a Ctrl-C", according to [What's New In Python 3.8](https://docs.python.org/3/whatsnew/3.8.html).
The Python documentation also warns that "Most systems require it to be in the range 0–127".
Our codes stay at 7 and below, apart from 130 for an interrupt.

The BSD [`sysexits(3)`](https://man.freebsd.org/cgi/man.cgi?query=sysexits&sektion=3) codes run from 64 (`EX_USAGE`) to 78 (`EX_CONFIG`), with 65 for bad input data, 70 for an internal software error, 74 for an I/O error, 75 for a temporary failure, and 76 for a protocol error.
None names a checksum or integrity failure.
FreeBSD's own manual page now says: "This interface has been deprecated and is retained only for compatibility.
Its use is discouraged."

Beyond the standards, comparable command-line tools use these codes:

| Tool | Success | Expected "difference" | Usage error | Fatal or internal | Interrupt | Range |
| --- | --- | --- | --- | --- | --- | --- |
| GNU `diff` | 0 | 1 | 2 ("trouble") | 2 ("trouble") | Not stated | 0 to 2 |
| `git diff --exit-code` | 0 | 1 | 129 (`usage`) | 128 (`die`) | Not stated | Not surveyed |
| `curl` | 0 | Not applicable | Not surveyed | One code per cause | Not stated | 0 to 99 |
| `rsync` | 0 | 23 and 24 (partial transfer) | 1 | One code per cause | 20 | 0 to 35 |
| `pytest` | 0 | 1 (tests failed) | 4 | 3 | 2 | 0 to 5 |
| provsnap | 0 | 5 (drift) | 2 | 1 | 130 | 0 to 7, and 130 |

The sources are the [GNU Diffutils manual](https://www.gnu.org/software/diffutils/manual/html_node/Invoking-diff.html), the [git-diff](https://git-scm.com/docs/git-diff) and [`api-error-handling`](https://git-scm.com/docs/api-error-handling) pages, [Everything curl](https://everything.curl.dev/cmdline/exitcode.html), the [`rsync` manual](https://download.samba.org/pub/rsync/rsync.1), and [pytest's exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html).
`diff` and `git diff --exit-code` treat a difference as an expected, nonzero outcome, which is how provsnap treats drift.
`provsnap diff --exit-code` follows them with its own code.
`curl` gives a distinct code to each cause, up to 99, which tells a script what failed and turns a gate on "integrity failed" into a list of numbers.
`pytest`, like provsnap, keeps a few codes that each mean a class of outcome.

Behind the exit codes sit typed exceptions.
Python's [exception documentation](https://docs.python.org/3/library/exceptions.html) encourages libraries to "derive new exceptions from the `Exception` class".
We keep an exception group in `__cause__`, which `raise ... from ...` sets.
[Requests](https://requests.readthedocs.io/en/latest/api/) roots its errors in `RequestException`, and HTTPX roots its [exceptions](https://www.python-httpx.org/exceptions/) in `HTTPError`, with families such as `TransportError` and `TimeoutException` below it.
[SQLite's result codes](https://www.sqlite.org/rescode.html) pair a "primary result code" for a broad category with an "extended result code" for detail, and state that "The names and numeric values for existing result codes are fixed and unchanging".
[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457), for HTTP APIs, makes a `type` URI "the problem type's primary identifier", separate from the HTTP status.
Our model has the same two levels: the exit code is the broad category, and the condition code, such as `lock.invalid_json`, is the stable detail.

That two-level model serves the people who gate on provsnap.
A company or lab that gates CI on `verify` or `licenses` needs 4 and 3 to mean exactly integrity and license.
Data publishers, and anyone who checks a lock, need an integrity failure that is never reported as a user's mistake.
Writers of other verifiers need the conditions, which the specification defines, and not our exit codes, which belong to provsnap's commands.

## Considered Options

1. The table below, with conditions whose exit code follows the input's origin, and provsnap's own defects at 1 (chosen).
2. Codes 0 to 3 as we first planned, plus one code for network failure.
3. The BSD `sysexits.h` values.
4. One exit code per condition, with 2 for every data condition and 6 for an invalid gzip stream.
5. A fixed code for a fixed condition, whatever its origin.
6. Exit 1 for one ID over two contents.

## Decision Outcome

We chose option 1.
It moves every expected outcome off the code that Python and `typer` use for a crash, keeps 1 for defects in provsnap, gives drift and integrity failure their own codes, and lets the same condition name the party whose input it was.
It keeps small codes, which our first design already made part of the contract.
It also stays clear of the shell's 126, 127, and signal range, apart from 130, which is the shell's own code for `SIGINT`.

### Rules

Every provsnap command uses these exit codes.

| Code | Meaning | Error family |
| --- | --- | --- |
| 0 | Success | None |
| 1 | Internal error: a defect in provsnap, never an expected outcome | `InternalError` |
| 2 | Usage or input error: bad flags, an invalid recipe, an unreadable or unsupported lock, a refused plan | `UsageError` |
| 3 | License gate blocked | `LicenseBlocked` |
| 4 | Integrity failure: a hash does not match where it must | `IntegrityError` |
| 5 | Not rebuilt as locked: upstream no longer matches the lock on a non-exact tier, or a bundle is partial; also `diff --exit-code` when two locks differ | `DriftDetected` |
| 6 | Upstream or network failure after retries | `UpstreamError` |
| 7 | Local store or environment failure: a full disk, a permission error, a locked store | `StoreError` |
| 130 | Interrupted | `Interrupted` |

- The error hierarchy in `_core/errors.py` has one root, which carries a stable string code, and the subclass family that the table names for each nonzero exit code.
- The public API never raises an `ExceptionGroup`.
  The engine boundary turns a group into one typed error by a fixed precedence (integrity, license, upstream, store, internal), and keeps the group as its `__cause__`.
- A rejection under the lock specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)) always reports its condition, a stable code such as `lock.invalid_json`.
  The exit code depends on the condition and on the origin of the rejected input.
- Seventeen conditions have one exit code whether the input came from the user, from upstream, or from the store.
  Fourteen always name a fault in the user's input, such as an invalid recipe or an unreadable lock, and exit 2.
  Three name an integrity failure and exit 4: a `snapshot_id` or a `licensing_id` that is not the digest of what it covers, and an index that disagrees with its lock (`index.lock_mismatch`).
- Two locks that share one `snapshot_id` and differ in what it covers fail with `lock.snapshot_id_mismatch`, exit 4, and likewise for `licensing_id`.
- Every other condition is a data condition, and its exit code follows the origin of the rejected input:
    - 2 for the user's input: the recipe, a file that it names, a command argument, a license registry that the user supplies, or a lock given to a command.
    - 6 for bytes fetched from upstream in this run.
    - 4 for bytes that a lock pins, read back from the store or from a bundle.
    - 1 for something that provsnap ships or builds itself, such as the schema of a built-in adapter or a registry that provsnap ships.
- That fourth origin takes precedence.
  A condition raised by what provsnap ships or builds exits 1, even when it is one of the 17 conditions with a fixed code: a lock that provsnap has just written and cannot read back exits 1, not 2.
- The origin rule covers the lock specification's conditions only.
  An interrupt (130), a store failure (7), an upstream failure (6), drift (5), and a license block (3) keep their codes wherever they arise.

### Consequences

- Good: drift and integrity failure have different codes, because one is expected and the other is an alarm.
- Good: `verify` reports a corrupt blob as an integrity failure, and a response that fails to parse is an upstream failure, so neither is reported as the user's error.
- Good: the condition says what was wrong, and the exit code says whose input it was.
- Good: a script that needs more detail than the exit code matches the stable condition code, never message text.
- Bad: one condition can exit with four different codes, so a user reading a code alone must know the origin rules to interpret it.
- Bad: provsnap's codes do not follow `sysexits.h`, so tools that interpret those values find none of them in provsnap's codes.
- Risk: an origin assigned wrongly in code would blame the wrong party, for example reporting a corrupt store blob as a usage error.
  The specification's `exit-codes` vectors and the CLI contract test are how we would notice.

### Confirmation

- The CLI contract test asserts each code ([ADR 0012](0012-typer-with-a-cli-contract-test.md)), and a test maps every error class to exactly one exit code and one documented string code.
- A subprocess test interrupts a run with `SIGINT` and checks that it exits with code 130.
- The lock specification's known-answer vectors include an `exit-codes` vector that fixes the code for each condition and origin ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- `src/provsnap/_core/errors.py` holds the hierarchy on the development branch; the CLI tests arrive with the CLI skeleton in M3a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).

## Pros and Cons of the Options

### The Table, with Origin-Dependent Data Conditions

Nine codes, a typed family per nonzero code, conditions that exit by origin, and provsnap's own defects at 1.

- Good, because no expected outcome shares the crash code; exit 1 always means a defect in provsnap.
- Good, because the code tells a script whose input to examine.
- Good, because the same condition reads correctly whether a blob came from the store or from upstream.
- Bad, because the origin rules are one more thing to learn and to implement correctly.

### Codes 0 to 3 as We First Planned, plus One Code for Network Failure

The first design's codes, 0 for success, 1 for a hash mismatch, 2 for usage, and 3 for a license block, plus a new code for network failure.

- Good, because it is the smallest change to the first design.
- Bad, because code 1 would still mean both a hash mismatch and a crash.
- Bad, because drift would still have no code.

### The BSD `sysexits.h` Values

Use 64 to 78 for errors.

- Good, because they are established and documented.
- Bad, because our first design already made small codes part of the contract, and `sysexits.h` has no code for a hash mismatch.
- Bad, because FreeBSD now marks the interface as deprecated and discourages its use.

### One Exit Code Per Condition

Each condition has one code, with 2 for every data condition and 6 for an invalid gzip stream.

- Good, because it is simpler: the condition alone fixes the code.
- Bad, because `verify` would then report a corrupt blob as an upstream failure, and a malformed response as a usage error.

### A Fixed Code for a Fixed Condition, Whatever Its Origin

The 17 fixed conditions keep their code even when provsnap itself produced the input.

- Good, because the 17 codes would never vary.
- Bad, because a lock that provsnap wrote and cannot read back would then exit with the code for a usage error, blaming the user for a defect in provsnap.

### Exit 1 for One Identifier over Two Contents

Two locks with one `snapshot_id` and different contents exit 1, on the reading that only a defect can produce them from locks that were checked.

- Good, because that reading is right about the cause.
- Bad, because it hides an integrity failure behind the code for a crash.

## Open Questions and Further Research

- How do CI users actually consume exit codes and condition codes?
  A short study of how teams gate on `diff`, `git`, and `pytest` codes, and of early users' CI scripts, would tell us whether the condition code also belongs on standard error in a fixed format, beside `--json`.
  (research priority: medium)
- Is the origin rule implemented consistently across every command?
  The `exit-codes` vector covers the specification's cases, and a property-based test that feeds each data condition through each origin, command by command, would cover the rest.
  (research priority: high)
- Should `MemoryError` and other interpreter-level failures be mapped to 7, as an environment failure, rather than left at Python's 1?
  The table says a full disk is 7, and memory exhaustion is a similar local failure; today it exits 1, the code Python gives an uncaught exception.
  We would test whether a top-level handler can catch it reliably.
  (research priority: low)
- Do the class names in the code match this record?
  `src/provsnap/_core/errors.py` names three families `LicenseBlockedError`, `DriftDetectedError`, and `RunInterruptedError`, where the table says `LicenseBlocked`, `DriftDetected`, and `Interrupted`, and it adds a `DataError` family for the data conditions, whose exit code follows the origin.
  The behavior matches; the names differ.
  (research priority: low)
- Do any users run provsnap under a supervisor that treats codes above 125 specially, so that 130 is misread?
  POSIX and Bash reserve that range for the shell, which is the reason we use 130; a check of common CI runners' handling of 130 would confirm it is read as an interrupt.
  (research priority: low)

## Related Decisions

- [ADR 0009](0009-anyio-for-concurrency.md): the exception-group precedence at the engine boundary, and the interrupt handling behind exit 130.
- [ADR 0011](0011-public-api-shape.md): typed exceptions with stable codes in the Python API.
- [ADR 0012](0012-typer-with-a-cli-contract-test.md): the CLI contract test that asserts each code, and the defaults of `typer`.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification that defines the conditions and their origins.
- [ADR 0026](0026-as-of-tiers.md): when `sync`, `verify`, and `diff` report drift.
- [ADR 0030](0030-license-engine.md): the license verdict behind exit 3.
- [ADR 0037](0037-store-and-catalog-consistency.md): store failures behind exit 7.

## References

1. [sys: System-specific parameters and functions](https://docs.python.org/3/library/sys.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-11-28.
2. [The Open Group Base Specifications Issue 8, Shell Command Language](https://pubs.opengroup.org/onlinepubs/9799919799/utilities/V3_chap02.html).
   The Open Group and IEEE, IEEE Std 1003.1-2024.
   Accessed 2026-11-28.
3. [Bash Reference Manual: Exit Status](https://www.gnu.org/software/bash/manual/html_node/Exit-Status.html).
   Free Software Foundation.
   Accessed 2026-11-28.
4. [What's New In Python 3.8](https://docs.python.org/3/whatsnew/3.8.html).
   Python Software Foundation.
   Accessed 2026-11-28.
5. [sysexits(3)](https://man.freebsd.org/cgi/man.cgi?query=sysexits&sektion=3).
   The FreeBSD Project, FreeBSD 15.1.
   Accessed 2026-11-28.
6. [GNU Diffutils: Invoking diff](https://www.gnu.org/software/diffutils/manual/html_node/Invoking-diff.html).
   Free Software Foundation.
   Accessed 2026-11-28.
7. [git-diff](https://git-scm.com/docs/git-diff).
   The Git project.
   Accessed 2026-11-28.
8. [Git: api-error-handling](https://git-scm.com/docs/api-error-handling).
   The Git project, unchanged since 2.37.0.
   Accessed 2026-11-28.
9. [Everything curl: Exit code](https://everything.curl.dev/cmdline/exitcode.html).
   Daniel Stenberg.
   Accessed 2026-11-28.
10. [rsync(1)](https://download.samba.org/pub/rsync/rsync.1).
    The rsync project.
    Accessed 2026-11-28.
11. [pytest: Exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html).
    pytest project, stable docs.
    Accessed 2026-11-28.
12. [Built-in Exceptions](https://docs.python.org/3/library/exceptions.html).
    Python Software Foundation, Python 3 documentation.
    Accessed 2026-11-28.
13. [Requests: Developer Interface](https://requests.readthedocs.io/en/latest/api/).
    Requests project, latest docs.
    Accessed 2026-11-28.
14. [HTTPX: Exceptions](https://www.python-httpx.org/exceptions/).
    Encode, HTTPX documentation.
    Accessed 2026-11-28.
15. [SQLite: Result and Error Codes](https://www.sqlite.org/rescode.html).
    SQLite project.
    Accessed 2026-11-28.
16. [RFC 9457: Problem Details for HTTP APIs](https://www.rfc-editor.org/rfc/rfc9457).
    M.
    Nottingham, E.
    Wilde, S.
    Dalal; IETF, July 2023.
    Accessed 2026-11-28.
