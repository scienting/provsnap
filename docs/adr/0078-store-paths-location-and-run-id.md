# ADR 0078: The Store's Default Location, Paths Built Only from Checked Digests and Fixed Names, and Run IDs of Time and Random Bits

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

The store is the directory that `$PROVSNAP_HOME` names, or by default `$XDG_DATA_HOME/provsnap/store` on Linux (`~/.local/share/provsnap/store` when that variable is unset) and `~/Library/Application Support/provsnap/store` on macOS.
Every path below the store's root is built from a digest string that matches the lock specification's grammar, from a run ID, or from a name of a fixed form, and from nothing else.
So no string from a lock or a provider can steer a write outside its directory.
A run ID is the run's UTC start time to the second and 32 random bits, such as `20261203T101500Z-1a2b3c4d`, and a run whose directory exists draws another.
This record proposes, for approval with the store milestone's review batch, the exact path forms, the snapshot directory's name, and the reading of an empty or relative `$PROVSNAP_HOME`.
It also proposes the internal error for a string outside the grammar, and a bound of 8 draws of a run ID.
The rest transcribes decisions we have made.

## Context and Problem Statement

[ADR 0037](0037-store-and-catalog-consistency.md) made the store a directory on local disk, `$PROVSNAP_HOME`, which defaults to the platform's user data directory.
It names the store's parts: each raw file once under `blobs/sha256/` and its hash, record-set tables under `tables/`, locks under `snapshots/`, partial downloads in `tmp/`, the catalog `catalog.sqlite`, and one journal per run at `runs/<run_id>/run.jsonl`.
It leaves three points to the store milestone, M2b ([ADR 0052](0052-milestones-with-local-exit-criteria.md)): which directory "the platform's user data directory" is, how a digest or a name becomes a path, and what a run ID is.

The location has a constraint from the network milestone.
[ADR 0063](0063-host-lock-in-a-per-user-location.md) put the host-lock files in `$XDG_STATE_HOME/provsnap/host-locks/` on Linux and in `~/Library/Application Support/provsnap/host-locks/` on macOS, outside every store, so that runs against two stores share a host's rate.
A store at the macOS user data directory under provsnap's own name, `~/Library/Application Support/provsnap/`, would hold that host-lock directory inside it.
On Linux, the [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/) has `$XDG_DATA_HOME` default to `$HOME/.local/share` when it is unset or empty, and treats a relative path in such a variable as invalid, to be ignored.

Paths are the second constraint.
The store turns digests into paths, and those digests come from locks, which provsnap reads as hostile input ([ADR 0028](0028-lock-versioning-and-strict-reading.md)), and from bytes that providers serve.
A string used as part of a path can leave its directory: `..` climbs out of it, and Python's `posixpath.join` documents that "If any component is an absolute path, all previous path components will be discarded" ([CPython `posixpath.py`](https://github.com/python/cpython/blob/3.12/Lib/posixpath.py)).
The lock specification's section "SHA-256 and Digest Strings" defines a digest string as `sha256:` followed by exactly 64 lowercase hexadecimal digits, matching `^sha256:[0-9a-f]{64}$`.
Our threat model asks that every path provsnap writes, in the store, a bundle, or an export, be built from validated digests or from names that pass a fixed ASCII grammar.
The store is the first writer that this binds.

A run needs a name before it has a snapshot ID.
[ADR 0037](0037-store-and-catalog-consistency.md) keeps each run's journal under `runs/` because a failed run has no snapshot ID, and a failed run is where the journal matters most.
A run ID names a directory, so it must pass the same fixed grammar.
Two runs that start on one store at once must not share one, and a reader who lists `runs/` is helped by names that sort by start time.

So the question this record answers is where the store lies by default, how every path below its root is formed, and what names a run.

## Decision Drivers

- No string that a lock, a provider, or a caller supplies can make the store read or write outside the directory meant for it.
- The default location follows each platform's convention for a user's data, and no store holds the host-lock directory of [ADR 0063](0063-host-lock-in-a-per-user-location.md).
- Where the store lies never depends on the working directory of the process.
- Two runs on one store never share a run ID, and run IDs sort by the time the run started.
- Run IDs and temporary names come from the random source that the caller passes in, so that a test can fix them ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- Every path rule can be tested without a disk.
- No directory of the store grows too large to list, however many blobs it holds.

## Prior Art and Market

Content-addressed stores name each object by its hash and spread the names over subdirectories.

- **Git:** In a repository's object store, "A newly created object is stored in its own file" ([`gitrepository-layout`](https://git-scm.com/docs/gitrepository-layout)).
  The objects "are splayed over 256 subdirectories" by the first two characters of their names, "to keep the number of directory entries in objects itself to a manageable number".
- **Nix:** A store path joins a hash part, "the 32 characters following /nix/store/", to a name, as in `/nix/store/qbhyj3blxpw2i6pb7c6grc9185nbnpvy-hello-2.10` ([`nix store path-from-hash-part`](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-store-path-from-hash-part)).
- **DVC:** Data Version Control keeps a content-addressed cache keyed by file hashes, "usually MD5" ([DVC internal files](https://doc.dvc.org/user-guide/project-structure/internal-files)).

Per-user locations follow the platform's conventions, and libraries compute them from the environment.

- **XDG:** `$XDG_DATA_HOME` is `$HOME/.local/share` when unset or empty, and a relative value is ignored ([XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/)).
- **`platformdirs`:** Version 4.14.9 gives a user data directory of `$XDG_DATA_HOME/<app>` on Linux when the variable holds an absolute path, and `~/.local/share/<app>` otherwise; on macOS it gives `~/Library/Application Support/<app>`, and its macOS class says that "XDG environment variables (e.g. `$XDG_DATA_HOME`) are supported and take precedence over macOS defaults" ([`platformdirs` 4.14.9](https://pypi.org/project/platformdirs/4.14.9/)).

Names that must not collide are drawn at random, or start with the time.

- **Python's `tempfile`:** `mkdtemp` draws names of eight characters from `abcdefghijklmnopqrstuvwxyz0123456789_`, tries to create each, and draws again on `FileExistsError`, up to `TMP_MAX` times (238,328 on our Linux machine), before it raises "No usable temporary directory name found" ([CPython `tempfile.py`](https://github.com/python/cpython/blob/3.12/Lib/tempfile.py)).
- **UUID version 7:** In Python 3.15, `uuid.uuid7` generates "a UUID from a Unix timestamp in milliseconds and random bits", and the layout in its source puts the 48 bits of the timestamp first ([CPython `uuid.py`](https://github.com/python/cpython/blob/3.15/Lib/uuid.py)).

| Tool | Default location | Path of a stored object | Other generated names |
| --- | --- | --- | --- |
| git | `.git` at the root of a working tree, or a bare `<project>.git` | `objects/`, the first two hex digits, then the rest | None in the object store |
| Nix | `/nix/store` | A hash part of 32 characters, a dash, and a name | None |
| DVC | The project's cache | Keyed by the file's MD5 hash | None |
| Python `tempfile` | The directory given, or the system's | Not applicable | Eight random characters, drawn again on a clash |
| UUID version 7 | Not applicable | Not applicable | A millisecond timestamp, then counter and random bits |
| Provsnap | `$PROVSNAP_HOME`, or `provsnap/store` in the user's data directory | `blobs/sha256/`, two levels of two hex digits, then all 64 | Run IDs of UTC seconds and 32 random bits; temporaries of 32 random hex digits |

The people who care are researchers on clusters, who often set `$PROVSNAP_HOME` to a project or scratch directory and run provsnap from many working directories, and anyone who inspects a store by hand and needs to tell its runs apart.

## Considered Options

1. A `store` directory inside provsnap's directory of the user's data; every path built from a checked digest, a run ID, or a name of a fixed form; run IDs of UTC time and random bits (chosen).
2. The store directly in provsnap's directory of the user's data, `~/.local/share/provsnap` or `~/Library/Application Support/provsnap`.
3. Paths joined from any string, followed by a check that the result lies below the root.
4. Run IDs of random bits alone, such as a version 4 UUID.
5. Run IDs from a counter kept in the store.
6. A snapshot's directory named by its whole snapshot ID, `sha256:` included.

## Decision Outcome

We chose option 1.
A `store` directory keeps the default on each platform's convention for a user's data, and on macOS it leaves the host-lock directory of [ADR 0063](0063-host-lock-in-a-per-user-location.md) beside the store rather than inside it.
Building each path from a value that has passed a fixed grammar, rather than checking a path after it is joined, closes every way out of a directory that a string could take.
No character outside the grammar ever reaches a path.
A run ID that starts with the time sorts runs by their start in a listing.
Its random bits, drawn from the caller's source, keep apart two runs that start in one second, while a test can still fix them.
Naming a snapshot's directory by the digits alone keeps every path of the store to one ASCII grammar with no colon.

### Rules

#### Rules We Have Decided

- The store is the directory that `$PROVSNAP_HOME` names; when that variable is unset, the store is the default directory.
- The default directory is `$XDG_DATA_HOME/provsnap/store` on Linux, or `~/.local/share/provsnap/store` when `$XDG_DATA_HOME` is unset, empty, or not an absolute path, as the XDG specification reads such a value.
  On macOS it is `~/Library/Application Support/provsnap/store`.
- Every path that provsnap writes or opens below the store's root is built from a digest string that matches `^sha256:[0-9a-f]{64}$`, from a run ID of the grammar below, or from a name of a fixed ASCII form, and from nothing else.
- A run ID is the run's start time in UTC to the second, then 32 random bits from the random source that the run's caller passes in, written as `20261203T101500Z-1a2b3c4d` and matching `^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$`.
- A run whose directory `runs/<run_id>/` already exists draws another run ID.
- The store holds the parts that [ADR 0037](0037-store-and-catalog-consistency.md) names: raw files under `blobs/sha256/`, temporary files under `tmp/`, the catalog `catalog.sqlite`, each run's journal at `runs/<run_id>/run.jsonl`, and a directory under `snapshots/` for each snapshot.
- A snapshot's directory holds its `snapshot.lock` and, at `runs/<run_id>.jsonl`, a hard link of the journal of each successful run of that snapshot ([ADR 0079](0079-run-journal-file.md)).
- Record-set tables lie under `tables/`, keyed by the record-set digest of [ADR 0023](0023-record-set-root-merkle-tree.md), and arrive with the engine milestone, M3a ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.

- A digest becomes part of a path as its 64 hexadecimal digits, without `sha256:`, and only after the whole digest string has matched `^sha256:[0-9a-f]{64}$`.
- A digest, run ID, or name outside its grammar that provsnap's own code hands to the path rules is misuse: a defect in provsnap, raised as a plain internal error with exit 1 ([ADR 0013](0013-exit-codes-and-error-model.md)).
  It is the second layer behind the grammar, since the strict lock reader already refuses a lock whose digests break it ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- A blob lives at `blobs/sha256/<h0h1>/<h2h3>/<hex>`: a directory named by its first two digits, inside it one named by its next two, and in that the file named by all 64.
- A snapshot's directory is `snapshots/<hex>/`, named by the 64 hexadecimal digits of its snapshot ID, without `sha256:` and without a colon, as a blob's file is named by its digits.
- The store lock is the file `store.lock` at the root ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), and the catalog is `catalog.sqlite` at the root, with SQLite's `-wal` and `-shm` files beside it.
- A run ID is drawn at most 8 times, the store's limit for drawing a temporary file's name ([ADR 0080](0080-store-lock-gc-and-rebuild.md)), and past it the store is `store.unusable`, a store error with exit 7.
  A run directory that exists for every one of those draws means a broken random source, which more draws would only hide.
- A temporary file is `tmp/partial-<32 hex digits>` for a download, `tmp/put-<32 hex digits>` for an API body, `tmp/snapshot-<32 hex digits>` for a `snapshot.lock` being written, or `tmp/catalog-<32 hex digits>` for a rebuild's new catalog, with SQLite's side files beside it; the digits come from the caller's random source ([ADR 0073](0073-store-permissions-temporaries-and-modes.md)).
- An empty `$PROVSNAP_HOME` gives the default directory, as an unset one does.
- A `$PROVSNAP_HOME` that holds a path that is not absolute is refused with `store.unusable`, a store error with exit 7 ([ADR 0013](0013-exit-codes-and-error-model.md)), so that where the store lies never depends on the working directory.
  Provsnap's host lock already refuses a relative lock directory with a store error in the same way.

### Consequences

- Good: no digest, name, or ID reaches a path before it has passed a fixed grammar, so `..`, an absolute path, a `NUL`, an uppercase digit, or a missing prefix never becomes part of one.
- Good: on macOS the store and the host-lock directory are siblings under `~/Library/Application Support/provsnap/`, and neither holds the other.
- Good: run IDs are readable, they sort by start time to the second, and they need no state shared between runs.
- Good: two levels of two hexadecimal digits give 65,536 leaf directories, so a store of a million blobs holds about fifteen files in each.
- Bad: a blob whose two fan-out directories do not exist yet costs two directory creations beside the four-step write of its file ([ADR 0037](0037-store-and-catalog-consistency.md)).
- Bad: on macOS provsnap ignores `$XDG_DATA_HOME`, where `platformdirs` would honor it, so a user who sets the XDG variables on macOS still finds the store in `~/Library/Application Support/provsnap/store`.
- Neutral: the default adds a `store` directory to the words "the platform's user data directory" of [ADR 0037](0037-store-and-catalog-consistency.md), whose text stays as it is ([ADR 0001](0001-record-architecture-decisions.md)).
- Risk: two runs that start in the same second on one store draw the same 32 bits with a probability of one in about 4.3 billion; the one that finds the directory taken draws again, so they never share a run ID.
- Risk: a user who sets `$PROVSNAP_HOME` to a relative path gets an error, where a reading relative to the working directory would have put a new store wherever each run started.

### Confirmation

- The store milestone's tests check these rules, those proposed for approval among them.
  `tests/unit/store/test_layout.py` checks the names below the root, a blob's path under two levels of two digits and then all 64, a snapshot's directory named by the 64 digits with no colon, and the temporary files' names and paths.
  It also checks the catalog's side files, the run's paths, and that a digest, run ID, or name outside its grammar is an internal error whose message does not echo it.
  It checks that an empty `$PROVSNAP_HOME` gives the default directory while a relative one is refused with `store.unusable`, and that an `$XDG_DATA_HOME` that is empty or relative is read as unset.
  `tests/unit/store/test_store.py` checks that a run opens the store where the environment says, and refuses a relative location before anything is made.
  `tests/unit/store/test_journal_file.py` checks that a run whose directory exists draws another run ID, and that past its draws the store is `store.unusable`.
  `tests/unit/store/test_snapshots.py` checks that a snapshot's directory holds its `snapshot.lock` and a hard link of each run's journal.
- No test checks where record-set tables lie, since they arrive with the engine milestone ([ADR 0081](0081-record-set-tables-land-in-m3a.md)).
- `src/provsnap/_store/layout.py` holds every path rule as pure functions, and `tests/unit/store/test_layout.py` checks them.
  A property test draws strings of every kind, from valid digests and names to `../`, absolute paths, `NUL`, non-ASCII digits, uppercase digits, and a missing prefix.
  Each either gives a path whose parts all lie below the directory of its kind, or raises the internal error, and no path holds `..`.
- The default directory is tested as a function of the environment, the platform, and the home directory, with no disk, as the host-lock directory of [ADR 0063](0063-host-lock-in-a-per-user-location.md) is.
  The run ID is tested over a fixed clock and a seeded random source.
- The mutation run covers `src/provsnap/_store/layout.py`, with no unexplained survivor ([ADR 0083](0083-mutation-testing-and-guards-of-the-store.md)).
- The store milestone's review shows the property test failing when the path builder accepts any string as a digest.

## Pros and Cons of the Options

### A Store Directory, Checked Paths, and Run IDs of Time and Random Bits

The rules above.

- Good, because no supplied string can steer a path outside its directory.
- Good, because the default follows each platform's convention and keeps the host-lock directory out of the store.
- Good, because run IDs sort by start time and need no shared state.
- Bad, because the path rules refuse what they do not know, so a later kind of file needs a new rule before the store can hold it.

### The Store Directly in Provsnap's Data Directory

The store would be `~/.local/share/provsnap` on Linux and `~/Library/Application Support/provsnap` on macOS.

- Good, because it matches the words of [ADR 0037](0037-store-and-catalog-consistency.md) most closely.
- Bad, because on macOS the host-lock directory of [ADR 0063](0063-host-lock-in-a-per-user-location.md) would lie inside the store.

### Paths Joined from Any String, Then Checked

The store would join each supplied string into a path and then check that the result lies below the root.

- Good, because it accepts any name that stays inside the root.
- Bad, because the check must account for `..`, an absolute component that discards the ones before it, and links, while a grammar checked first leaves nothing to account for.

### Run IDs of Random Bits Alone

A run would be named by a random value, such as a version 4 UUID.

- Good, because collisions are even rarer.
- Bad, because a listing of `runs/` would no longer sort by start time, and a reader could not tell when a run began from its name.

### Run IDs from a Counter

The store would keep a counter and give each run the next number.

- Good, because the IDs would be short and ordered.
- Bad, because every run would have to update shared state under a lock before it could name its journal, and two stores would reuse the same numbers.

### A Snapshot's Directory Named by Its Whole Snapshot ID

The directory would be `snapshots/sha256:<hex>/`.

- Good, because the directory's name would equal the ID that the lock records.
- Bad, because the colon would be the one character of any store path outside the fixed ASCII grammar of the others.

## Open Questions and Further Research

- Should the store's layout carry a version of its own, so that two provsnap versions can share one `$PROVSNAP_HOME`?
  [ADR 0037](0037-store-and-catalog-consistency.md) asked it, and `PRAGMA user_version` still versions only the catalog (research priority: low).
- Should provsnap honor the XDG variables on macOS, as `platformdirs` does?
  A survey of where macOS users of scientific tools expect their data would tell us (research priority: low).
- Do two levels of fan-out suit the filesystems our users have, at the store sizes they reach?
  A measurement of creation and listing times with a million blobs on ext4, XFS, Btrfs, APFS, and NFS would tell us (research priority: low).
- The parents of the store's root are not checked, as [ADR 0073](0073-store-permissions-temporaries-and-modes.md) records, so a parent that another user can write could redirect the store; whether a common cluster layout exposes users to that is unmeasured (research priority: medium).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval, and under which the text of ADR 0037 stays as it is.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the injected random source and clock from which run IDs are drawn.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit 7 for a store error.
- [ADR 0023](0023-record-set-root-merkle-tree.md): the record-set digest that keys a table's directory.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): the strict lock reader, which reads every lock as hostile input.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store's parts and its default location, which this record makes exact.
- [ADR 0063](0063-host-lock-in-a-per-user-location.md): the host-lock directory, which the default store leaves outside itself.
- [ADR 0073](0073-store-permissions-temporaries-and-modes.md): the modes, the random names of temporaries, and the refusal of links below the root.
- [ADR 0079](0079-run-journal-file.md): the journal file under `runs/<run_id>/` and its link from a snapshot's directory.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store lock, whose file this record places.
- [ADR 0081](0081-record-set-tables-land-in-m3a.md): the tables under `tables/`, which arrive in M3a.
- [ADR 0082](0082-how-writers-build-a-lock.md): the one writer of a snapshot's directory.
- [ADR 0083](0083-mutation-testing-and-guards-of-the-store.md): the mutation run over the path rules.

## References

1. [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/).
   freedesktop.org, version 0.8, 2021-05-08.
   Accessed 2026-12-03.
2. [`posixpath.py`](https://github.com/python/cpython/blob/3.12/Lib/posixpath.py).
   Python Software Foundation, CPython 3.12 branch, read in the installed copy of Python 3.12.16.
   Accessed 2026-12-03.
3. [gitrepository-layout](https://git-scm.com/docs/gitrepository-layout).
   The Git project, Git 2.54.0 manual, read in the installed copy.
   Accessed 2026-12-03.
4. [`nix store path-from-hash-part`](https://nix.dev/manual/nix/2.34/command-ref/new-cli/nix3-store-path-from-hash-part).
   NixOS project, Nix 2.34.9 manual, read in the installed copy.
   Accessed 2026-12-03.
5. [Internal Directories and Files](https://doc.dvc.org/user-guide/project-structure/internal-files).
   DVC documentation, Iterative, undated.
   Accessed 2026-11-28.
6. [`platformdirs` 4.14.9](https://pypi.org/project/platformdirs/4.14.9/).
   The `platformdirs` project, the modules `unix.py`, `macos.py`, and `_xdg.py`, read in the installed package.
   Accessed 2026-12-03.
7. [`tempfile.py`](https://github.com/python/cpython/blob/3.12/Lib/tempfile.py).
   Python Software Foundation, CPython 3.12 branch, read in the installed copy of Python 3.12.16.
   Accessed 2026-12-03.
8. [`uuid.py`](https://github.com/python/cpython/blob/3.15/Lib/uuid.py).
   Python Software Foundation, CPython 3.15 branch, read in the installed copy of Python 3.15.2.
   Accessed 2026-12-03.
