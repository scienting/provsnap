# ADR 0076: Free Space Is Checked Before a Run's First Request and Again at Each File, and a Full Disk Is a Store Error

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

A run that would need more disk than is free fails with exit 7 before it sends its first request, and each download checks again, at its response's head, that its file fits before it writes a byte.
Running out of space at any write is a store error, exit 7, never a defect or a network error.
We chose this because the files that provsnap fetches reach tens of gigabytes, a full disk breaks other work on the machine, and a run that fails after its first request has already spent the provider's capacity.
How the store measures free space, the total that its caller declares, the moments of the per-file checks, their lack of a margin, and the treatment of an exhausted quota are proposed and not yet approved.
We approve or change them with the store milestone's batch of records.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) found that nothing checked free space, while a ChEMBL lock needs about 36 gigabytes free at its peak: the archive is 5,764,252,857 bytes, and its one database member is 30,480,314,368 bytes.
The PubChem bulk path needs 25 to 110 gibibytes for a realistic selection, and the disk preflight applies to it ([ADR 0035](0035-pubchem-fetch-paths.md)).
ADR 0037 ruled that "Before a download, a preflight compares free space with the `Content-Length` plus the adapter's declared unpacked size", and that running out of space, `ENOSPC`, is a store error, exit 7.
It also stated a goal among its drivers: "A run that would fill the disk stops before it starts, with a clear error."

The threat model that we approved sharpens the goal.
Its threat is a ChEMBL selection or the PubChem bulk path on a small disk, which leads to a full disk that breaks other work on the machine.
The test it gives is that, given a fake free-space reading below the need, the run fails with exit 7 before its first request.
A check before each download, read literally, runs after the response's head has arrived, which is after the run's first request.
So a run needs a check before it sends anything, against a total that it knows in advance, as well as the check at each file.
The check at each file catches what the total could not know: a file longer than its declared size, or space that another program used meanwhile.

Linux reports a filesystem's free space through `statvfs`, whose `f_bavail` is the "Number of free blocks for unprivileged users" and `f_frsize` the "Fragment size" ([`statvfs(3)`](https://man7.org/linux/man-pages/man3/statvfs.3.html)).
A write can fail for two reasons of space ([`write(2)`](https://man7.org/linux/man-pages/man2/write.2.html)).
One is `ENOSPC`, when the device "has no room for the data", and the other is `EDQUOT`, when "The user's quota of disk blocks" on the filesystem "has been exhausted".
A user whose filesystem enforces quotas can meet the second while the device still has room.

So the question this record answers is when the store checks free space, against what need, and how it reports a disk that runs out.

## Decision Drivers

- A run that cannot fit fails before it sends its first request, so the provider serves nothing that is thrown away.
- A file that turns out larger than declared, or a disk that another program fills meanwhile, fails before the file's first byte is written.
- Running out of space, for whatever reason, gives one clear store error, exit 7.
- The check needs no number that no source gives us.
- The store's tests can fake the free space, so the checks are tested without filling a disk.

## Prior Art and Market

Package managers check free space before they fetch or install.

- **APT:** before downloading archives, `CheckFreeSpaceBeforeDownload` calls `statvfs` on the archive directory, compares the free blocks with the bytes still to fetch, and fails with the message "You don't have enough free space in" the directory ([APT source, `private-download.cc`](https://salsa.debian.org/apt-team/apt/-/raw/main/apt-private/private-download.cc)).
  It uses `f_bavail` when APT downloads as an unprivileged sandbox user and `f_bfree` otherwise, and it skips the check when it only prints the URLs or does not download.
- **RPM:** its `--ignoresize` option says "Don't check mount filesystems for sufficient disk space before installing this package", so RPM checks by default ([rpm(8)](https://rpm-software-management.github.io/rpm/man/rpm.8.html)).
- **Reserving space:** `posix_fallocate` lets a program reserve a file's space ahead, after which "subsequent writes to bytes in the specified range are guaranteed not to fail" for lack of space ([`posix_fallocate(3)`](https://man7.org/linux/man-pages/man3/posix_fallocate.3.html)).
  Where a filesystem lacks the call, the C library emulates it, and "There is a race condition where concurrent writes from another thread or process could be overwritten with null bytes".

| Tool | When it checks | Against what |
| --- | --- | --- |
| APT | Before downloading archives | The bytes still to fetch, against the archive directory's free blocks |
| RPM | Before installing a package | The space the package needs on each mounted filesystem |
| Provsnap | Before a run's first request, and at each file's head | The total that the run declares, then each file's length and unpacked size |

Provsnap checks twice where APT checks once, because its sizes come from a plan made before any request and then from each response, and the two can differ.
The people who care are cluster users with quotas, users of laptops and continuous-integration runners with small disks, and the providers, who serve nothing to a run that was never going to finish.

## Considered Options

1. A preflight over the run's declared total before its first request, and a check at each file's head, with no margin (chosen).
2. A check at each download's head only.
3. The preflight over the declared total only.
4. Reserving each file's space with `posix_fallocate` before writing it.
5. Either check with a fixed margin kept free beyond the need.

## Decision Outcome

We chose option 1.
The preflight over a declared total meets the threat model's test: with too little space, the run fails before its first request, and the provider serves nothing.
The check at each file's head catches what a declared total cannot know, and it fails before the file's first byte, so no partial file is left half written for nothing.
Treating an exhausted quota like a full device gives the user one error for one problem, whichever limit was reached.
No margin is kept, because no source gives us one, and a margin we invented would refuse runs that fit.

### Rules

#### Rules We Have Decided

- A run whose need exceeds the free space fails with exit 7 before it sends its first request.
- Before a download is written, the store compares free space with the file's `Content-Length` plus the unpacked size that the adapter declares for it ([ADR 0037](0037-store-and-catalog-consistency.md)).
- A need above the free space fails with the store error `store.no_space`, exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- Running out of space, `ENOSPC`, at a write of the store is `store.no_space`, exit 7.
- The PubChem bulk path's downloads take the same checks ([ADR 0035](0035-pubchem-fetch-paths.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **Free space** is the filesystem's `f_bavail` times its `f_frsize`, from `statvfs` on the store's `tmp/` directory.
- **The preflight over a declared total.**
  Before a run sends its first request, the store compares free space with the total that the run's caller declares: the sum of the files' declared lengths and unpacked sizes.
  A need above the free space is `store.no_space`, and no request is sent.
  The engine declares the total from its plan when it arrives; until then the store's tests declare it.
- **The checks at each file,** each with no margin beyond the need:
    - When a partial file starts over, the need is the head's length plus the unpacked size that the caller declared when it opened the download, zero by default.
    - When a partial file with a stored head is resumed, the need is the length less the bytes held, plus that declared size.
    - Before an API response body is written, the need is its length.
- A check at a file fails before the file's first body byte is written.
- **An exhausted quota.**
  `ENOSPC` and `EDQUOT` from any write, sync, or rename of the store both mean that the disk has no room for the user, and both are `store.no_space`.
  Any other system error of the store is `store.io_failed`, exit 7, whose message names the error by its symbolic name, such as `EIO`.

### Consequences

- Good: a run that cannot fit fails before it asks the provider for anything, which spares the provider and the user's time.
- Good: a file that is larger than declared, or a disk that fills meanwhile, fails at the file's head, before a byte is written.
- Good: the user sees one error for a full disk and for an exhausted quota, with exit 7.
- Bad: with no margin, a run whose need equals the free space may fill the disk to its last block, which is the outcome the threat model calls a full disk.
  The check prevents runs that cannot fit, not runs that fit exactly.
- Bad: the preflight is only as good as the sizes that the plan declares, and a file of unknown size counts for nothing until its head arrives.
- Neutral: two runs that start at once each see the same free space, and both may pass their preflights; the later writes then meet `ENOSPC` or `EDQUOT`, which is `store.no_space`.
- Risk: the free space that `statvfs` reports may not reflect a user's quota on every filesystem; a write that then meets `EDQUOT` still fails with `store.no_space`, after the run has started.

### Confirmation

The store milestone's tests check these rules, those proposed for approval among them.
A test that sets the free space does so through a scripted disk around the store's file calls, or through the contract suite's harness.

- `tests/fault/test_store_download.py` checks that in a run composed from the store, the network client, and the download, with a free-space reading one byte below the declared total, the run fails with `store.no_space`, and the fault server's arrival log stays empty.
  `tests/contract/test_blob_store.py` checks that the preflight passes a total up to the free space and refuses one above it.
- `tests/fault/test_store_download.py` checks that with a reading one byte below a file's need, its download fails with `store.no_space` after the response's head and before the partial file holds a byte, and nothing is promoted.
- `tests/unit/store/test_blobs_partials.py` and `tests/contract/test_blob_store.py` check that a partial that starts over needs its length and the declared unpacked size, and one that is resumed the rest of its length and that size.
  `tests/unit/store/test_blobs_storing.py` and the contract suite check that an API response body needs its length free before a byte is written.
  `tests/unit/store/test_files_writing.py` checks that a need equal to the free space passes and one byte more fails, with no margin.
- `tests/unit/store/test_blobs_storing.py` checks that an `ENOSPC` injected at a chosen write of a partial file, and at the write of an API response body, fails the run with `store.no_space`, exit 7, and leaves no blob under the digest.
  The failed run leaves `tmp/` without its file, but for a partial that a later run could resume, which [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md) keeps.
- `tests/unit/store/test_disk.py` checks that `ENOSPC` and `EDQUOT` at a write, a sync, a rename, or a directory's creation are `store.no_space`, and that any other error of the system is `store.io_failed`, named by its symbolic name.
- `tests/unit/store/test_files_writing.py` checks that the free space is measured on the descriptor of `tmp/`, and that the system's measure of a real directory is zero bytes or more.
  No test checks that it is `f_bavail` times `f_frsize`.
- No test checks yet that the PubChem bulk path's downloads take the same checks, since that path arrives with a later milestone.

The milestone's review package shows the tests failing with each control disabled: a preflight over the total that always passes, a check at each file that always passes, and `ENOSPC` mapped to `store.io_failed`.

## Pros and Cons of the Options

### A Preflight on the Declared Total, and a Check at Each File

The rules above.

- Good, because a run that cannot fit fails before its first request, as the threat model's test asks.
- Good, because each file is checked again against its served length before a byte is written.
- Bad, because the preflight depends on the sizes that the plan declares.
- Neutral, because each check is one `statvfs` call, one for the run and one for each file.

### A Check at Each Download's Head Only

The rule of [ADR 0037](0037-store-and-catalog-consistency.md) read literally: check each file when its response's head arrives.

- Good, because the check uses the length that the host serves, which is exact.
- Bad, because the first check comes after the first request, so a run that cannot fit still asks the provider for files that it throws away, and the threat model's test fails.

### The Preflight on the Declared Total Only

Check once before the run, and never again.

- Good, because it is one check, with one error before anything is sent.
- Bad, because a file larger than declared, or a disk that another program fills meanwhile, would be found only by `ENOSPC` in the middle of a body, after its bytes have been fetched.

### Reserving Each File's Space

Call `posix_fallocate` for each file's length before writing it, so that its writes cannot fail for lack of space.

- Good, because a reserved file's writes are guaranteed not to fail for lack of space.
- Bad, because where a filesystem lacks the call, the C library's emulation can overwrite concurrent writes with null bytes, and macOS, which provsnap supports, is not covered by the Linux page that states the guarantee.
- Bad, because it reserves each file only when its download starts, so the run still learns that it cannot fit after its first request.

### A Fixed Margin

Keep a fixed amount or fraction of the disk free beyond every need.

- Good, because a run would never fill the disk to its last block.
- Bad, because no source gives us a margin, and one we chose could refuse runs that fit, on the small disks where the check matters most.

## Open Questions and Further Research

- Does the free space that `statvfs` reports reflect a user's quota on the filesystems that clusters use?
  If not, the preflight can pass while the quota is nearly spent, and the run fails at a write instead.
  A test on a filesystem with quotas would tell us whether the store should also read the quota (research priority: medium).
- Should the checks keep a margin, so that a run never fills the disk to its last block?
  A survey of what users' disks hold beside a store, and of the margins other tools keep, would tell us whether a margin is worth the runs it refuses (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store error, such as a full disk.
- [ADR 0035](0035-pubchem-fetch-paths.md): the PubChem bulk path, whose downloads take the same checks.
- [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md): the ChEMBL archive, whose size and unpacked size a plan declares.
- [ADR 0037](0037-store-and-catalog-consistency.md): the disk preflight before a download, and `ENOSPC` as a store error.
- [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md): the partial files whose start-over and resume take the checks at each file.

## References

1. [statvfs(3)](https://man7.org/linux/man-pages/man3/statvfs.3.html).
   Linux man-pages 6.19.
   Accessed 2026-12-03.
2. [write(2)](https://man7.org/linux/man-pages/man2/write.2.html).
   Linux man-pages 6.19, 2026-02-08.
   Accessed 2026-12-03.
3. [`private-download.cc`](https://salsa.debian.org/apt-team/apt/-/raw/main/apt-private/private-download.cc), function `CheckFreeSpaceBeforeDownload`.
   The APT team, Debian, main branch.
   Accessed 2026-12-03.
4. [rpm(8)](https://rpm-software-management.github.io/rpm/man/rpm.8.html).
   RPM project, RPM 6.1.90 manual.
   Accessed 2026-12-03.
5. [posix_fallocate(3)](https://man7.org/linux/man-pages/man3/posix_fallocate.3.html).
   Linux man-pages 6.19, 2026-02-08.
   Accessed 2026-12-03.
