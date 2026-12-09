# ADR 0073: The Store Sets Exact Modes, Refuses Links Below Its Root, and Creates Temporary Files Exclusively Under Random Names

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

A store that provsnap creates has mode 0700, and a store whose directories group or others can write is refused, exit 7, unless a setting declares it shared.
A store declared shared has directories of mode 0770; a catalog, catalog side files, and store lock of 0660; blobs of 0444; and partial files and journals of 0600.
It accepts directories that others can write, and it keeps a directory's `setgid` bit as the administrator set it.
Every mode is set exactly, so that the user's `umask` cannot narrow it, and temporary files are created exclusively, without following a link, under random names from a source that the caller passes in.
We chose these rules because clusters put stores on shared directories, `tmp/` sits inside the store, and a store that followed a planted link or trusted a predictable name would write into another user's files.
Parts of this record are proposed and not yet approved, and we approve or change them with the store milestone's batch of records.
They are the refusal of links below the root, the check of who owns the store, read-only blobs in a private store, and the random names.
They also cover the mode of a snapshot's lock, a private store's other modes, and the mode of new directories above the root.

## Context and Problem Statement

The store of [ADR 0037](0037-store-and-catalog-consistency.md) is a directory tree: the catalog and the store lock at its root, blobs under `blobs/`, temporary files under `tmp/`, journals under `runs/`, and locks under `snapshots/`.
Its location is `$PROVSNAP_HOME` or a default under the user's home ([ADR 0078](0078-store-paths-location-and-run-id.md)).
On a laptop the tree is the user's alone.
On a cluster it often is not: a lab may point every member's `$PROVSNAP_HOME` at one group directory, so that each file is downloaded once for all of them.

The threat model that we approved names what can go wrong there.
On a shared group directory, another user can plant a symbolic link at a predictable name under `tmp/`, so that provsnap writes through the link into the victim's files.
That user can also alter blobs in a store that others can write, so that shared blobs change under every user.
The [Common Weakness Enumeration](https://cwe.mitre.org/data/definitions/59.html) lists the first case as CWE-59, "Improper Link Resolution Before File Access".
The threat model answers with a control that we approved.
The store is created with mode 0700, and a store whose directories are writable by group or others is refused, exit 7, unless a setting declares it shared.
Temporary files are created exclusively, without following links, under random names from an injected source, and the catalog's connection is hardened, which [ADR 0074](0074-catalog-checked-open-and-connection.md) covers.

The control names no modes for a shared store, so we settled them: what a group needs to share a store, and what each member keeps to itself.

Modes do not come out as asked by default.
Linux gives a new directory the mode asked for, less the bits of the process's `umask`, when no default access control list applies ([`mkdir(2)`](https://man7.org/linux/man-pages/man2/mkdir.2.html)), and the `umask` modifies the permissions of every new file and directory that `open(2)` and `mkdir(2)` create ([`umask(2)`](https://man7.org/linux/man-pages/man2/umask.2.html)).
Our probes, on Linux with the locked Python interpreters, found that under a `umask` of 022 a directory asked for with 0770 comes out 0750, and a file asked for with 0660 comes out 0640.
A shared store built that way locks its own group out of writing.
A setting of the mode on the new descriptor after creation gives back the mode asked for.

The `setgid` bit adds a second trap.
A directory made in a parent that carries the `setgid` bit carries the bit too, and it takes its parent's group ([`mkdir(2)`](https://man7.org/linux/man-pages/man2/mkdir.2.html)).
A `setgid` bit on a group directory makes the directories created in it take the group rather than their creator's own, which is why git sets it on a shared repository's directories ([git-init](https://git-scm.com/docs/git-init)).
Our probes found that under a parent of mode 02770 and a `umask` of 022 a new directory is 02750, and that setting it to exactly 0770 clears the bit.
A directory made inside it then no longer inherits the bit, so the shared store breaks one level down.

Links and names are the third.
`open(2)` with `O_CREAT` and `O_EXCL` fails with `EEXIST` when the path exists, and "When these two flags are specified, symbolic links are not followed"; `O_NOFOLLOW` makes an open fail with `ELOOP` when the last component of the path "is a symbolic link" ([`open(2)`](https://man7.org/linux/man-pages/man2/open.2.html)).
`O_NOFOLLOW` guards only the last component, so a link in place of a directory on the way, such as `tmp/` itself, is followed unless each directory is opened in turn.

The store's root has parents too, and a parent that another user can write would let that user replace the root.

So the question this record answers is which modes the store's files and directories take, which stores provsnap accepts, and how it creates temporary files and opens what lies below the root.

## Decision Drivers

- No other user can make provsnap write through a link into a file that user chose.
- A private store is the user's alone, and provsnap refuses one that another user can write.
- A group can share one store on a cluster, with every member able to read and add blobs, when it declares the store shared.
- The modes that a store gets do not depend on the `umask` of whoever created a file.
- An administrator's `setgid` bit on a group directory keeps working at every level of the store.
- A test can choose the names that the store draws.
- The checks accept a store placed below a cluster's scratch directory.

## Prior Art and Market

- **Git:** `git init --shared` sets `core.sharedRepository` "so that files and directories under `$GIT_DIR` are created with the requested permissions", and "When not specified, Git will use permissions reported by `umask`(2)".
  Its `group` value makes the repository "group-writable, (and `g+sx`, since the git group may not be the primary group of all users)" ([git-init](https://git-scm.com/docs/git-init)).
  So git, too, treats sharing as a setting, sets the `setgid` bit on a shared repository's directories, and does not leave group write to the `umask`.
- **Python:** `tempfile.mkstemp` "Creates a temporary file in the most secure manner possible", with "no race conditions in the file's creation, assuming that the platform properly implements the `os.O_EXCL` flag" ([`tempfile`](https://docs.python.org/3/library/tempfile.html)).
  "The file is readable and writable only by the creating user ID."
- **OpenSSH:** with `StrictModes`, on by default, `sshd` checks "file modes and ownership of the user's files and home directory before accepting login", because "novices sometimes accidentally leave their directory or files world-writable" ([`sshd_config(5)`](https://man.openbsd.org/sshd_config)).
- **`pnpm`:** its store's integrity check "does not make a store that is writable by untrusted users safe" ([`pnpm` store settings](https://pnpm.io/settings/store)).
  The reason it gives is that "an attacker who can write to the store can alter both cached package contents and the metadata used to verify them".
- **Nix:** "Store objects are immutable: Once created, they do not change" ([Nix store objects](https://nix.dev/manual/nix/stable/store/store-object)), and [ADR 0037](0037-store-and-catalog-consistency.md) records that Nix makes finished outputs read-only.

| Tool | Sharing among users | Modes of new files | Temporary files |
| --- | --- | --- | --- |
| Git | `--shared=group`, a setting | As the setting asks, group-writable with `g+sx` on directories | Not covered here |
| Python `tempfile` | Not covered | Readable and writable by the creator only | Exclusive creation |
| `pnpm` | Warns that untrusted writers defeat its check | Not covered here | Not covered here |
| Provsnap | A store declared shared, by a setting | Exact, against the `umask`, with an inherited `setgid` bit kept | Exclusive creation, no link followed, names from an injected source |

The people who care are researchers on clusters and their administrators, who already run git repositories and Conda environments in group directories, and every user whose home directory sits next to other users' on one machine.

## Considered Options

1. Exact modes, a walk from the root that follows no link, checks of owner and write bits, exclusive temporary files under injected random names, and a shared store by setting (chosen).
2. Modes left as the `umask` narrows them, as git leaves them when `--shared` is not given.
3. Private stores only, with every store that group or others can write refused.
4. The same rules, with every parent of the root checked as well, as `sshd` checks a user's home.
5. Temporary files made by Python's `tempfile`.

## Decision Outcome

We chose option 1.
Exact modes make a store look the same whatever the `umask` of the user who created a file, which a group needs before it can share a store.
Keeping an inherited `setgid` bit keeps the administrator's group arrangement working at every depth.
Refusing a store that others can write unless it is declared shared keeps a private store private by default, and the setting lets a lab share one store knowingly.
Creating temporary files exclusively under random names, and following no link below the root, means that a link planted in the store is refused or never reached.
We leave the root's parents unchecked, because a check would refuse every store below a directory that all users can write, such as a sticky scratch directory where we expect cluster users to keep stores.
We accept the risk that remains.

### Rules

#### Rules We Have Decided

- A store that provsnap creates has mode 0700, unless it is declared shared.
- A store whose directories are writable by group or others is refused with `store.unusable`, exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)), before anything in it is read or written, unless a setting declares it shared.
  The setting's name is chosen with provsnap's other settings, when the engine and the command-line interface are built.
- In a store declared shared:
    - Every directory, the root included when provsnap creates it, has mode 0770.
    - The files `catalog.sqlite`, its `-wal` and `-shm` files, and `store.lock` have mode 0660.
    - Blobs have mode 0444.
    - Partial files and journals have mode 0600.
    - Directories that group or others can write are accepted.
- A rebuild's new catalog is created with the mode of the catalog that it becomes by rename, 0660 in a store declared shared, and its side files follow it ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- Every mode is set exactly, on the new file's or directory's descriptor after it is created, so that the `umask` cannot narrow it.
- A directory's `setgid` bit stays as the administrator set it: a new directory's exact mode keeps the `setgid` bit that it inherited from its parent, and the store never sets a `setgid` bit that a directory did not inherit.
- Temporary files are created exclusively, without following links, under random names drawn from a source that the caller passes in ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- A name that exists already is drawn again, up to the store's limit of 8 draws ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), and past it the store is `store.unusable`.
- The parents of the store's root are not checked.
  A parent that another user can write would let that user replace the root with a link to a directory of their own.
  Our threat model records that as a residual risk, as it does for the parents of the host-lock directory ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **Links.**
  The root may be reached through links in the user's own path, which are the user's setting.
  Below the root nothing is followed: every directory and file is opened one component at a time from the root's descriptor, with `O_NOFOLLOW` and `O_CLOEXEC`.
  Each is checked on its descriptor, where a directory must be a directory and a file a regular file.
  A link below the root is refused with `store.unusable`.
- **Whose store.**
  In a private store, the root and every directory that the store opens must be owned by the user and writable by neither group nor others, as provsnap checks the host-lock directory ([ADR 0063](0063-host-lock-in-a-per-user-location.md)).
  A store declared shared accepts directories that its group or others can write, whoever owns them.
- **Read-only blobs.**
  Blobs have mode 0444 in a private store too, set on the partial file before its sync and its rename, as the Nix store makes its outputs read-only.
  A root that provsnap creates keeps other users out with its mode 0700; an existing root of mode 0755, which the write-bit check accepts, lets other users read the blobs, as it lets them read every other file below it.
- **A private store's other modes.**
  In a private store, `catalog.sqlite`, its `-wal` and `-shm` files, and `store.lock` have mode 0600, and so does a rebuild's new catalog, which becomes the catalog.
  In either kind of store, a partial file, an API response body being written, a snapshot's lock being written, and a journal have mode 0600.
- **Directories above the root.**
  Each missing directory above the root is created with mode 0700, as the host-lock directory's missing parents are.
- **Random names.**
  The source of random names has a `getrandbits` method, as Python's `random.Random` has; the process passes `random.SystemRandom()`, and a test passes a seeded `random.Random`.
  A name holds 128 random bits, written as 32 hexadecimal digits.
- **A snapshot's lock.**
  `snapshot.lock` has mode 0444, as a blob has, set before its sync, and its snapshot's directory has the mode of every other directory of the store.

### Consequences

- Good: a link planted below the root is refused or never reached, and a planted name is never written through, because creation is exclusive and the names cannot be predicted.
- Good: a group shares a store with modes that do not depend on any member's `umask`, and the administrator's `setgid` bit carries the group to every new directory.
- Good: a store that another user can write is refused unless the user has declared it shared, so a private store cannot quietly become shared.
- Good: a test passes a seeded source and knows every name the store will draw, so a test can plant a link exactly where the store will look.
- Bad: in a shared store, every member can change or delete the store's blobs and catalog.
  The hashing read of [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md) detects a changed blob, but members must trust each other not to replace files, as the documentation of `pnpm` says of its own store.
- Bad: a store kept in a directory that the user does not own, without the shared setting, is refused, and the user must move it or declare it shared.
- Neutral: partial files and journals stay private to their writer even in a shared store, so no member can read the journals of the others.
- Risk: a parent of the root that another user can write lets that user replace the root, and provsnap does not check for it; the default root sits under the user's own home, where this does not arise.
- Risk: a default access control list on a shared directory can grant permissions that the mode bits do not show, and the store reads only the mode bits.
- Risk: a directory that another process created first is taken as it is, without `fchmod`, which a shared store needs: another member may own it, and our probe on Linux found that `fchmod` of a directory that another user owns fails with `EPERM`.
  A creator killed between its `mkdir` and its `fchmod`, or one whose `fchmod` fails, therefore leaves that directory for good with the mode that it was created with, less the bits of the creator's `umask`.
  Under a `umask` of 022, a shared store's directory below the root then stays 0750, and a root that provsnap creates, which its `mkdir` makes with mode 0700, stays 0700, so the other members of the group cannot add to it.

### Confirmation

The store milestone's unit tests in `tests/unit/store/` check these rules, those proposed for approval among them.
Most of them run twice, on the system's disk and on the in-memory disk of `tests/fakes/disk.py`, each under a `umask` of 022 unless a test sets another.

- `tests/unit/store/test_disk.py` checks that a root whose mode is 0777, 0770, or 0702 is refused with `store.unusable` unless the store is declared shared, and then accepted, and that every directory below the root that the store opens is checked the same way.
- `tests/unit/store/test_disk.py` checks that a root, a directory, or a catalog that another user owns is refused in a private store; the test fakes the user ID that the store is given, as the host lock's tests do.
- `tests/unit/store/test_disk.py` checks that a new root is 0700 whatever the `umask`, that an existing root keeps its mode, and that each missing directory above the root is created with mode 0700.
- `tests/unit/store/test_disk.py` and `tests/unit/store/test_files_writing.py` check that a new directory is 0700, or 0770 in a shared store, or 02770 under a `setgid` root, whose own new directories keep the bit, and that no directory gains a bit that it did not inherit.
- `tests/unit/store/test_disk.py` checks that a new file's mode is set exactly, so that the `umask` narrows nothing, and that the directories, the catalog, and the store lock take the modes of each kind of store.
  `tests/unit/store/test_files_writing.py` checks under several masks that every temporary file is 0600 and a rebuild's new catalog has the catalog's mode, and that a file is made read-only before its sync and its rename.
  `tests/unit/store/test_catalog_open.py`, `tests/unit/store/test_lock.py`, and `tests/unit/store/test_journal_file.py` check the modes of the catalog and its side files, of `store.lock`, and of a run's directory and its journal.
  `tests/unit/store/test_catalog_rebuild.py` and `tests/unit/store/test_maintenance_rebuild.py` check that a rebuild's new catalog is 0600 in a private store and 0660 in a shared one.
- `tests/unit/store/test_disk.py` checks that a link in place of a directory or a file below the root is refused and never followed, its target unchanged, while a link on the way to the root is followed.
  `tests/unit/store/test_files_writing.py` checks that a link planted at `tmp/`, at a directory under `blobs/`, and at the name that a seeded source will draw is never followed: the link's target is unchanged, and the store draws another name or refuses.
  `tests/unit/store/test_blobs_reading.py` checks that a link in place of `blobs/` is refused, and so is one in place of a blob.
- `tests/unit/store/test_files_writing.py` checks that a name is drawn at most 8 times before the store is `store.unusable`, and `tests/unit/store/test_layout.py` that a name holds 128 random bits as 32 lowercase hexadecimal digits and that a seeded source draws the same names.
- `tests/unit/store/test_snapshots.py` and `tests/unit/store/test_files_writing.py` check that `snapshot.lock` is made read-only before its sync and its rename, in a directory of the store's mode.
- The store checker in `tests/storecheck/`, written without reading the store's code, checks every directory's mode and every blob's mode after the milestone's end-to-end runs, in `tests/fault/test_store_exit_scenario.py` and `tests/fault/test_store_processes.py`.
  `tests/storecheck/test_check.py` checks the checker on stores built by hand, with a directory that dropped or gained a `setgid` bit, a directory left to the `umask`, and a blob that can be written among them.
- No test checks that the process passes `random.SystemRandom()` as the source of names, since the engine milestone composes the process.
  Nor does any test check that the parents of the root go unchecked.

The milestone's review package shows the tests failing with each control disabled.
They are a root created with mode 0755, the write-bit check skipped, modes left to the `umask`, an inherited `setgid` bit dropped, `O_NOFOLLOW` dropped from the walk, `O_EXCL` dropped from temporary files, and names drawn from a counter.

## Pros and Cons of the Options

### Exact Modes, a Walk That Refuses Links, and a Shared Store by Setting

The rules above.

- Good, because no planted link below the root is followed, and no temporary name can be predicted.
- Good, because a shared store's modes do not depend on any member's `umask`, and the `setgid` bit survives.
- Good, because a private store stays private unless the user declares otherwise.
- Bad, because every file and directory is opened one component at a time, which is more code than opening a path.
- Bad, because a shared store still trusts every member of its group.

### Modes Left as the `umask` Narrows Them

Create files and directories with the modes asked for and let the `umask` narrow them, as git does without `--shared`.

- Good, because it is what `open(2)` and `mkdir(2)` do by default, and a user's `umask` expresses the user's own wishes.
- Bad, because under a `umask` of 022 a shared store's directories come out 0750, and the group cannot add blobs.
- Bad, because a setting of the mode that clears an inherited `setgid` bit would break the group arrangement one level down, and a mode left to the `umask` cannot keep the bit only where it was inherited.

### Private Stores Only

Refuse every store that group or others can write, with no shared setting.

- Good, because the store would trust no one but its user.
- Bad, because a lab on a cluster could not share one store, and every member would download every file again, which multiplies the load on the providers that [ADR 0033](0033-network-politeness.md) protects.
- Bad, because the control that we approved names a shared setting.

### The Same Rules, with Every Parent Checked

Walk from `/` to the root and refuse the store if any directory on the way is writable by another user, as the `StrictModes` setting of `sshd` does for a user's home.

- Good, because a parent that another user can write could no longer be used to replace the root.
- Bad, because the check would refuse every store below a directory that all users can write, such as a sticky scratch directory on a cluster.
- Neutral, because the default store sits under the user's home, whose parents are the system's.

### Temporary Files from Python's `tempfile`

Create each temporary file with `tempfile.mkstemp` in the store's `tmp/`.

- Good, because the module creates files exclusively and readable by the creator only, and it is in the standard library.
- Bad, because it draws its own names, so a test cannot choose them, which the control asks for.
- Bad, because it takes the directory by its path, so a link in place of `tmp/` would be followed.

## Open Questions and Further Research

- Should the store also refuse a directory whose default access control list grants another user write access?
  Linux applies a directory's mode "in the absence of a default ACL" ([`mkdir(2)`](https://man7.org/linux/man-pages/man2/mkdir.2.html)), and an access control list can grant rights that the mode bits do not show.
  A survey of how cluster filesystems set them would tell us whether this matters in practice (research priority: medium).
- Do the shared store's modes and the `setgid` rule behave the same on macOS, which provsnap supports without testing ([ADR 0007](0007-supported-platforms-and-python-versions.md))?
  A test on a macOS machine would tell us (research priority: low).
- What does the writer of a snapshot do when that snapshot's `snapshot.lock` already exists, since two runs of one recipe can share a snapshot ID while other parts of their locks differ ([ADR 0017](0017-lock-in-three-parts.md))?
  This record sets only the file's mode; the question is settled with the commands that write locks ([ADR 0082](0082-how-writers-build-a-lock.md)) (research priority: medium).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): Linux and macOS, with macOS untested.
- [ADR 0008](0008-pure-core-behind-six-ports.md): randomness comes from a source that the caller passes in.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store that cannot be used.
- [ADR 0017](0017-lock-in-three-parts.md): the parts of a lock, of which only `content` sets the snapshot ID.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store's layout and its four-step write.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the host-lock directory's owner check, which the private store's check follows.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the hashing read that detects a blob changed by another member of a shared store.
- [ADR 0074](0074-catalog-checked-open-and-connection.md): the catalog's half of the same control, and what a catalog file must be.
- [ADR 0078](0078-store-paths-location-and-run-id.md): the store's location and the grammar of every path below its root.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store's numbers, among them the limit of 8 draws.
- [ADR 0082](0082-how-writers-build-a-lock.md): the writer of a snapshot's lock.

## References

1. [CWE-59: Improper Link Resolution Before File Access](https://cwe.mitre.org/data/definitions/59.html).
   MITRE, Common Weakness Enumeration.
   Accessed 2026-12-03.
2. [mkdir(2)](https://man7.org/linux/man-pages/man2/mkdir.2.html).
   Linux man-pages 6.19, 2026-02-11.
   Accessed 2026-12-03.
3. [umask(2)](https://man7.org/linux/man-pages/man2/umask.2.html).
   Linux man-pages 6.19.
   Accessed 2026-12-03.
4. [open(2)](https://man7.org/linux/man-pages/man2/open.2.html).
   Linux man-pages 6.19, 2026-02-08.
   Accessed 2026-12-03.
5. [git-init](https://git-scm.com/docs/git-init).
   The Git project, last updated in 2.54.0.
   Accessed 2026-12-03.
6. [tempfile: Generate Temporary Files and Directories](https://docs.python.org/3/library/tempfile.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-12-03.
7. [sshd_config(5)](https://man.openbsd.org/sshd_config).
   OpenBSD manual pages.
   Accessed 2026-12-03.
8. [Settings: Store](https://pnpm.io/settings/store), section `verifyStoreIntegrity`.
   pnpm documentation.
   Accessed 2026-12-03.
9. [Store Object](https://nix.dev/manual/nix/stable/store/store-object).
   NixOS project, Nix 2.34.9 Reference Manual.
   Accessed 2026-12-03.
