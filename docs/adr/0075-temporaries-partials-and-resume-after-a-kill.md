# ADR 0075: A Resumable Partial File Survives an Error or an Interrupt, Keyed by Digests of Its URLs, and Every Other Temporary File Is Removed

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

A run removes its own temporary files on every exit path that the process controls, with one exception.
A partial download that a later run could resume, because it has a strong ETag, its host resumes, and its head is stored, is kept with its row when the run ends by an error or an interrupt.
`gc` removes temporary files older than its grace period, kept partials included, but `gc` runs only when the user asks, so a kept partial holds its disk until a later run of the same request resumes it or the user runs `gc`.
A partial's catalog row is keyed by the SHA-256 of its request's URL, and its stored head holds the SHA-256 of the URL that answered.
A run after a kill can then resume it under the rule that a resume continues only from the URL where the file began, and no URL is written to the store.
We chose this because a download of several gigabytes interrupted near its end should not start again from zero, while a temporary file that no run can use should not outlive its run.
Four parts are proposed and not yet approved.
A cancellation counts as an interrupt, since a Ctrl-C reaches a run as one, so a run keeps its resumable partials on any end but its own normal return.
A partial that fails its final check is removed in every case, a partial whose promotion has begun is never kept, and the sync of a large partial is one call.
We approve or change them with the store milestone's batch of records.

## Context and Problem Statement

The network milestone writes each download into a sink that the store provides, the partial file under `tmp/`.
It resumes a body that breaks off within the same call only with a strong ETag, restarting from zero on any 200 answer to a range, and checking `Content-Range` ([ADR 0033](0033-network-politeness.md)).
A resume reads the partial file back and hashes it again, because Python's hash objects cannot save their state ([ADR 0037](0037-store-and-catalog-consistency.md)).
HTTP itself forbids a weak validator here: "A client MUST NOT generate an If-Range header field containing an entity tag that is marked as weak" ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.txt), Section 13.1.5).

We added a rule to the network milestone after a review of its download: a response carries the URL that answered after any redirects.
A download resumes only when a range answer's final URL equals the final URL of the response that began the file, and otherwise it starts again from byte zero.
Without it, a resume redirected to another resource with the same strong ETag and length would be spliced onto the partial.
Two files can share both when a host builds its ETags from a file's modification time and length, as `nginx` does for the static files it serves ([`nginx` source](https://raw.githubusercontent.com/nginx/nginx/master/src/http/ngx_http_core_module.c), `ngx_http_set_etag`).
The same rule writes the final URL only in redacted form, as provsnap writes every URL ([ADR 0065](0065-redacting-http-library-log-records.md)).

The store has to carry that rule across a kill.
A process killed with `SIGKILL` runs no cleanup, so its partial files stay under `tmp/`, and the next run must find the partial of a request and know whether an answer comes from the URL where the file began.
A URL in clear may hold a value that provsnap must never write, and a redacted URL cannot tell apart two URLs that differ only in a redacted value.

The threat model that we approved adds a control on temporary files: a run removes its own temporary files on every exit path, and `gc` removes temporary files older than the grace period.
Its reason is the size of what a run can leave: a killed unpack of the ChEMBL archive, whose one member is 30,480,314,368 bytes ([ADR 0037](0037-store-and-catalog-consistency.md)), would leave that much in `tmp/`.
Read as written, the control also removes a partial download when a run fails or the user presses Ctrl-C, which throws away a download of the 5,764,252,857-byte ChEMBL archive at 90 percent.
Yet [ADR 0037](0037-store-and-catalog-consistency.md) keeps partial downloads so that they resume.
And `gc` does not run on its own, since "Nothing is deleted implicitly" ([ADR 0037](0037-store-and-catalog-consistency.md)), so a kept partial is bounded only by a later run or by the user.

The last force is the sync that makes a promoted file durable ([ADR 0037](0037-store-and-catalog-consistency.md)).
`fsync` "blocks until the device reports that the transfer has completed" ([`fsync(2)`](https://man7.org/linux/man-pages/man2/fsync.2.html)), so it cannot poll for cancellation, while [ADR 0009](0009-anyio-for-concurrency.md) asks every worker-thread call to be short or to poll.

So the question this record answers is what a run keeps of its temporary files on each way it can end, how a later run finds a partial to resume without a URL written, and what that costs.

## Decision Drivers

- A run that fails or is interrupted near the end of a large download does not throw its bytes away.
- No temporary file that no run can use outlives its run, on any exit path that the process controls.
- A resume after a kill continues only from the URL where the file began, as a resume within one run does.
- No URL is written to the store, in clear or redacted.
- Nothing is deleted implicitly, and the user can always reclaim the disk.
- A partial that is whole and wrong never survives its run.
- Cleanup is bounded in time ([ADR 0009](0009-anyio-for-concurrency.md)).

## Prior Art and Market

Download tools keep a partial file and enough state beside it to continue.

- **`curl`:** given `-C -`, it works out "where/how to resume the transfer" from the output file it is given ([curl man page](https://curl.se/docs/manpage.html)).
- **`aria2`:** it uses "a control file to track the progress of a download", named after the file "with `.aria2` appended" ([`aria2c` manual](https://aria2.github.io/manual/en/html/aria2c.html)).
  "Usually a control file is deleted once download completed", and "Normally if you lose a control file, you cannot resume download".
- **`pip`:** release 25.1 added "support to enable resuming incomplete downloads", with a `--resume-retries` flag, and release 25.2 made "Automatic download resumption and retrying" the default ([pip changelog](https://pip.pypa.io/en/stable/news/)).

| Tool | What it keeps to resume | Where the resume state lives |
| --- | --- | --- |
| `curl -C -` | The partial output file | The file's own size |
| `aria2` | The partial file | A control file beside it, removed when the download completes |
| Provsnap | The partial file under `tmp/` | A catalog row keyed by the request URL's digest, holding the head: length, ETag, `Last-Modified`, and the final URL's digest |

Provsnap's state sits in the catalog rather than beside the file, so that `gc`, the run's cleanup, and the next run read it through one index.
A file without a row is then a temporary file to remove, not a download to trust.
The people who care are users of the bulk paths, who download files of tens of gigabytes ([ADR 0035](0035-pubchem-fetch-paths.md)), and users of laptops and continuous integration, where a run may be stopped by hand or by a time limit.

## Considered Options

1. Keep a resumable partial with its row after an error or an interrupt, remove every other temporary file on every exit path, and key a partial by digests of its URLs (chosen).
2. Remove every temporary file on every exit path, as the control reads alone.
3. Keep every temporary file until `gc` removes it.
4. Key a partial by its URL, in clear or redacted.
5. Remove a kept partial after a time, without `gc`.

## Decision Outcome

We chose option 1.
Keeping only a partial that a later run could resume saves the large downloads that matter.
Removing every other temporary file keeps the control's purpose: no API response being written, no snapshot lock being written, and no partial that could not be resumed outlives its run.
Keying the row by the request URL's digest lets a later run find the partial without the URL.
Keeping the final URL's digest in the head lets the download compare the answering URL's digest with it, so a resume after a kill keeps the rule that a resume within one run keeps.
`gc` removes kept partials once they pass the grace period, and the user documentation says that a kept partial holds its disk until a resume or `gc`, because `gc` runs only when asked.

### Rules

#### Rules We Have Decided

- A run records each temporary file that it creates or takes over.
  On every exit path that the process controls, a return, an error, a cancellation, or an interrupt, the run's close removes them with their catalog rows, in a shielded scope bounded by 5 seconds ([ADR 0009](0009-anyio-for-concurrency.md), [ADR 0064](0064-politeness-numbers.md)).
- One exception narrows that rule: a partial download that a later run could resume is kept with its row when the run ends by an error or an interrupt.
  Such a partial has a strong ETag, a host whose policy resumes, and its head stored.
  Every other temporary file is removed on every exit path.
- A process that is killed runs no exit path, and its partial files stay for the next run to resume or to start over.
- `gc` removes temporary files older than its grace period ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), kept partials included, with their rows.
- `gc` runs only when the user asks, so a kept partial holds its disk until a later run of the same request resumes it or the user runs `gc`; the user documentation says so.
- A partial's catalog row is keyed by the SHA-256 of the canonical text of its request's URL.
- A partial's stored head holds the file's length, its ETag, its `Last-Modified` value, and the SHA-256 of the canonical text of the final URL, the one that answered after any redirects.
  The download compares the digest of the URL that answers a range with the stored one, and no URL is written.
- A download resumes only when the range answer's final URL is the final URL of the response that began the file, and otherwise starts again from byte zero.
- A resume needs a strong ETag, a 200 answer to a range restarts the file, `Content-Range` is checked, and the partial file is hashed again before it is resumed ([ADR 0033](0033-network-politeness.md), [ADR 0037](0037-store-and-catalog-consistency.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- A cancellation counts as an interrupt in the exception above.
  A Ctrl-C reaches a run through the engine's synchronous bridge as a cancellation, not as a `KeyboardInterrupt` ([ADR 0009](0009-anyio-for-concurrency.md)), and a library caller's cancellation stops a run the same way.
  The exception's reason, that a Ctrl-C during a large download must not lose its progress, needs this reading, which takes an interrupt to be every way a run is stopped.
  So a run that ends in any way but its own normal return keeps every resumable partial with its row, whether it ends by an error, a `KeyboardInterrupt`, or a cancellation, each also inside an exception group.
  A normal return removes every temporary file.
- A partial that fails the second pass of its promotion ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)) is removed in every case, even when the rule above would keep it, because it is whole and wrong.
- A partial whose promotion has begun is never kept, even when the rule above would keep it.
  Once its download has handed it to the store to promote, it holds its whole file or is wrong, and a download resumes only a partial shorter than its head's length, so no later run could resume it.
  The run's close removes it however the run ends, as when the run is canceled during its second pass or its placement fails.
- The sync of a partial before its rename is one worker-thread call.
  An `fsync` cannot poll for cancellation, so the sync of a partial of 30 gigabytes is the one call that the rule of [ADR 0009](0009-anyio-for-concurrency.md) cannot shorten.
  An interrupt that arrives during it is raised again after the synchronous bridge's 5 seconds of cleanup, and the process then waits for the call when the portal ends, which a second Ctrl-C breaks.
  This departs from the rule that every worker-thread call is short or polls for cancellation; whether to sync in steps instead is open (see Open Questions and Further Research), and the one call stands until we decide.

### Consequences

- Good: a run that fails or is interrupted near the end of a large download keeps its bytes, and the next run of the same request continues from them.
- Good: a resume after a kill continues only from the URL where the file began, and the store writes no URL to do it.
- Good: every temporary file that no run can use is removed when its run ends, so after a run that ends on a path the process controls, `tmp/` holds only partials that a later run can resume.
- Bad: a kept partial holds its disk until a later run of the same request or the user's `gc`; a user who never repeats the request and never runs `gc` keeps it indefinitely.
- Bad: a resume after a kill reads the whole partial file again before it continues.
- Bad: under the proposed one sync, a Ctrl-C during the sync of a very large partial waits for the device, and only a second Ctrl-C ends the wait.
- Neutral: a partial without a strong ETag, or on a host whose policy does not resume, is removed when its run fails, and the next run downloads the file from the start.
- Risk: a process that is killed leaves even its partials that cannot be resumed under `tmp/`, until a later run of the same request starts them over or `gc` removes them.
  The store checker of the milestone's tests checks what `tmp/` holds after each run.

### Confirmation

The store milestone's process, fault, unit, and contract tests check these rules, those proposed for approval among them.

- `tests/fault/test_store_processes.py` checks that a child process killed with `SIGKILL` in the middle of a body is followed by a run that resumes from the byte the partial held, with a range request that the fault server's log shows.
  `tests/fault/test_store_download.py` checks the same of a partial that a failed run kept.
- `tests/fault/test_store_download.py` checks that a resume answered from another URL with the same ETag and length starts the file again.
- `tests/fault/test_store_processes.py` checks that a partial that another process holds is not appended to, and that two runs that fetch one file at once leave one blob.
  `tests/unit/store/test_files_writing.py` and `tests/contract/test_blob_store.py` check that a run holds its partial's lock until its close, and that of two runs only one takes a kept partial.
- `tests/fault/test_store_download.py` runs the network milestone's resume cases, a changed ETag, a 200 to a range, a wrong `Content-Range`, a weak ETag, and a resume that gains nothing, again against the real partial file, and none promotes a spliced blob.
- `tests/contract/test_blob_store.py`, `tests/unit/store/test_blobs_partials.py`, and `tests/unit/store/test_store.py` check that after each exit path, a return, an error, an interrupt, and a cancellation, `tmp/` holds no file of the run but the resumable partials kept unless the run returned, with their rows.
  The contract suite checks an error and an interrupt inside an exception group too, and `tests/unit/store/test_blobs_storing.py` checks a store error, a full disk at a write.
  `tests/unit/store/test_blobs_partials.py` checks that only a partial with a strong ETag, from a host that resumes, with its head stored, is kept, and that a removal that hangs is passed over once the close's bound has passed.
- `tests/fault/test_store_interrupt.py` checks that a `SIGINT` to a child process with a real store reaches its run as a cancellation and leaves only its resumable partial in `tmp/`, with its row.
- `tests/unit/store/test_gc.py` and `tests/unit/store/test_maintenance_gc.py` check that `gc` removes a temporary file older than its grace period, a kept partial with its row included.
- `tests/unit/store/test_blobs_partials.py` checks that a partial's row is keyed by the SHA-256 of its request URL's canonical text, as the download keys it, and that its head is stored before the first body byte; `tests/unit/store/test_catalog_rows.py` checks that the head reads back whole.
  `tests/fault/test_canary_sweep.py` checks that a secret in the queries of the downloads' URLs reaches neither the catalog's rows, its log, nor any other file under the store's root.
- `tests/unit/store/test_blobs_storing.py` checks that a partial that fails its second pass is removed with its row, even when its run fails and its head could resume.
  It also checks that a run canceled during a promotion's second pass, and a failed run whose verified partial could not be placed, keep no partial of that download.
- No test checks that the sync of a partial before its rename is one worker-thread call, nor what a Ctrl-C does during that sync.
  Nor does any test check that `gc` runs only when the user asks, or what the user documentation says of a kept partial, since the commands and their documentation arrive with the engine milestone.

The milestone's review package shows these tests failing with each control disabled: a run's close that removes nothing, a resumable partial removed on an interrupt or a cancellation, and a partial kept after its promotion has begun.
The disabled controls also include `gc` that leaves `tmp/` alone, and a stored head whose URL digest is ignored on a resume.

## Pros and Cons of the Options

### Keep a Resumable Partial, Remove the Rest, and Key by Digests

The rules above.

- Good, because the downloads worth keeping survive an error or a Ctrl-C.
- Good, because a resume after a kill keeps the rule on final URLs, and no URL is written.
- Good, because every other temporary file still goes when its run ends.
- Bad, because a kept partial holds its disk until a resume or the user's `gc`.

### Remove Every Temporary File on Every Exit Path

Apply the control as written: every temporary file goes when its run ends, however it ends.

- Good, because `tmp/` would hold nothing after any run that the process controls.
- Bad, because a Ctrl-C or a failure near the end of a download of several gigabytes would throw the bytes away, and the next run would download it all again from the provider.
- Neutral, because a kill would still leave partials, so resuming after a kill would still need the keys.

### Keep Every Temporary File Until `gc`

Remove nothing at the end of a run, and let `gc` collect what is old.

- Good, because nothing that might be useful is lost.
- Bad, because API responses being written, locks being written, and partials that cannot be resumed would pile up in `tmp/` until the user runs `gc`, which nothing makes them do.

### Key a Partial by Its URL

Store the request URL and the final URL in the row, in clear or redacted.

- Good, because a row would say which file it holds, for a reader of the catalog.
- Bad, because a URL in clear may hold a value that provsnap never writes, and the catalog would hold it.
- Bad, because a redacted URL cannot tell apart two URLs that differ only in a redacted value, so a resume could be matched to the wrong file.

### Remove a Kept Partial After a Time, Without `gc`

Have each run remove kept partials older than some age, so that their disk is bounded without the user.

- Good, because a kept partial's disk would have a bound.
- Bad, because a run would delete files that it was not asked to delete, against [ADR 0037](0037-store-and-catalog-consistency.md).
- Bad, because the age would be a new number, and another run might be about to resume the partial.

## Open Questions and Further Research

- Should a large partial be synced in steps, each time it has gained a fixed amount since its last sync, so that the sync before its rename covers at most that amount?
  It would keep the rule of [ADR 0009](0009-anyio-for-concurrency.md) as worded, at the cost of more syncs on a large download and a new number of the store's, with 67,108,864 bytes as a starting value to measure.
  We decide it with the store milestone's batch (research priority: medium).
- Should a run tell the user which partials it kept and how much disk they hold, so that the user can decide to run `gc`?
  The user documentation states the rule, but a run that reports it would make the cost visible (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0009](0009-anyio-for-concurrency.md): shielded cleanup with timeouts, and the rule on worker-thread calls that the one sync departs from.
- [ADR 0033](0033-network-politeness.md): resuming only with a strong ETag, and the checks of a range answer.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem bulk path and its downloads of tens of gigabytes.
- [ADR 0037](0037-store-and-catalog-consistency.md): `tmp/`, hashing a resumed partial again, the four-step write, and nothing deleted implicitly.
- [ADR 0064](0064-politeness-numbers.md): the 5 seconds that a canceled run gives its cleanup.
- [ADR 0065](0065-redacting-http-library-log-records.md): the redacted form in which provsnap writes a URL.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the second pass that a partial must pass before it is promoted.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog that holds a partial's row, and the one path for its writes.
- [ADR 0076](0076-disk-space-before-and-during-a-run.md): the free space checked when a partial starts over or resumes.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): `gc`, its grace period, and its removal of temporary files.

## References

1. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.txt), Section 13.1.5.
   Roy Fielding, Mark Nottingham, and Julian Reschke, editors, IETF, June 2022.
   Accessed 2026-12-03.
2. [fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html).
   Linux man-pages 6.19, 2026-02-08.
   Accessed 2026-12-03.
3. [curl man page](https://curl.se/docs/manpage.html), option `-C, --continue-at`.
   The curl project, curl 8.24.0.
   Accessed 2026-12-03.
4. [aria2c(1)](https://aria2.github.io/manual/en/html/aria2c.html), sections "Control File" and `--continue`.
   The aria2 project, aria2 1.37.0 documentation.
   Accessed 2026-12-03.
5. [Changelog](https://pip.pypa.io/en/stable/news/), releases 25.1 (2025-04-26) and 25.2 (2025-07-30).
   The pip developers, pip documentation.
   Accessed 2026-12-03.
6. [`ngx_http_core_module.c`](https://raw.githubusercontent.com/nginx/nginx/master/src/http/ngx_http_core_module.c), function `ngx_http_set_etag`.
   The nginx project, master branch.
   Accessed 2026-12-03.
