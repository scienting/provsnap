# ADR 0090: The Command-Line Tool Prints Every String Through One Escaping Printer and Every Member's Code, and the Python API Exports `lock`, `verify`, Their Result Types, and the Root Error, Loaded on First Use

## Status

Accepted

## Date

2026-12-07

## Decision in Brief

The engine milestone, M3a, ships the command-line tool's first commands, `lock`, `verify`, `gc`, and `store rebuild`, each with `--json`, and `provsnap --version`.
Every byte the tool prints passes one printer, which escapes control characters and Unicode bidirectional and format controls as visible escapes and never strips them.
On failure the tool prints the code of the error and of every member of the group behind it, so an interrupt never hides an integrity alarm.
The exit code follows [ADR 0013](0013-exit-codes-and-error-model.md) and [ADR 0070](0070-one-order-for-every-error-family.md), with 130 for an interrupt.
`provsnap` exports `lock` and `verify` as synchronous functions, with `LockResult`, `VerifyReport`, `ProvsnapError`, and `__version__`, and `provsnap.aio` exports the asynchronous `lock` and `verify`.
`provsnap.sources` and `provsnap.testing` exist, provisional until 0.1.
The exit codes, the order of a group, the printing of every member's code, the escaping of untrusted strings, the notice for the default contact, and the exported names transcribe decisions we have made.
The commands' names and flags, the console script and `__main__`, the printer's set of escapes, ASCII-only `--json` and its shape, and the names `interrupted`, `exit`, and `canceled` for a group's members are proposed.
So are the bridge and exit 130 for an interrupt, the notices, among them the default contact's whenever that contact is in use and the note for large runs, and `lock` exiting 0 on a blocked verdict.
So are the error codes that this milestone adds, what messages may hold, the functions' signatures, their private entry points, their loading on first use, and the committed `__all__` lists.
So is the rule that `gc` and the rebuild fail at once with `store.locked` when a run holds the store lock.
None of these is approved yet, and we approve or change them with the engine milestone's batch of records.
We chose this because the tool prints strings from providers, locks, and the names of files that a hostile party can shape, and because ADR 0011 promised the public API in this milestone.

## Context and Problem Statement

Several records left the tool and the Python API to the engine milestone.

- [ADR 0012](0012-typer-with-a-cli-contract-test.md) chose `typer`, confined it to `provsnap.cli`, and said that a contract test, `tests/contract/test_cli_contract.py`, "runs each command in a subprocess and asserts its exit code and the shape of its `--json` output", arriving "with the CLI skeleton in M3a".
- [ADR 0013](0013-exit-codes-and-error-model.md) fixed nine exit codes, 0 to 7 and 130 for an interrupt, and [ADR 0070](0070-one-order-for-every-error-family.md) fixed which member of a group of errors is raised.
  ADR 0070 also said that "The command-line tool prints the code of every member of the group, so an interrupt never hides an integrity alarm from the user".
  We have also decided that an interrupt, a `SystemExit`, and a cancellation keep their own class in a group's cause, so that the tool can show them for what they are rather than as defects.
- [ADR 0011](0011-public-api-shape.md) made `lock` and `verify` public functions, synchronous in `provsnap` and asynchronous in `provsnap.aio`, and its Confirmation says that "The public API arrives in M3a".
  We have since decided that this milestone exports those two functions, and that `provsnap.sources` and `provsnap.testing` exist and stay provisional until 0.1, as [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) makes the adapter protocol.
  We then decided that `provsnap` also exports the types that the two functions return and the root of provsnap's errors, so that a caller need not import a private module, and keeps `__version__`.

The threat model that we approved adds three controls that land here.
Every untrusted string that provsnap prints, from a provider, a lock, a recipe, or the name of a file, has its C0 and C1 controls and its Unicode bidirectional and other format controls escaped.
And `--json` output "escapes and never strips".
When the default contact is in use, `lock` prints a one-line notice that asks the user to set their own ([ADR 0034](0034-user-agent-with-a-contact-address.md)).
And a test interrupts a run with Ctrl-C and expects exit 130.

Four facts shape the rest.
Our design applies the license gate to `export` and `bundle` only, and never gates reading record sets from the local store, while [ADR 0013](0013-exit-codes-and-error-model.md) reserves exit 3 for a blocked gate; so `lock` needs a rule for a blocked verdict.
`typer` prints its own exceptions, and with its rich output it can add "the values of the local variables" to them ([Typer, exceptions](https://typer.tiangolo.com/tutorial/exceptions/)), which could carry a secret past provsnap's redaction.
Every import of a provsnap module runs `provsnap/__init__.py` first, the pure core's imports included, so the root module must not pull in the engine, `pyarrow`, or `typer`.
And a plugin is imported only when a recipe names it ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)), so `import provsnap` must import none.

So the question this record answers is what the tool's commands, output, and exit codes are, how it prints strings it does not trust, and what the Python API exports and how it is loaded.

## Decision Drivers

- No string that a provider, a lock, a recipe, or the name of a file supplies can move the cursor, rewrite a line, or reorder text on the user's terminal, in text or in `--json`.
- A script reads the outcome from the exit code and the `--json` object, never from message text.
- No failure hides another: a user sees every member's code, and an interrupt is never shown as a defect.
- Every byte the tool prints passes one place that can be tested.
- `import provsnap` stays fast and imports no third-party code that a call does not need, plugins above all.
- The Python API and the command-line tool run the same engine entry points, so they cannot disagree.
- The public surface is stated and held fixed by a test ([ADR 0011](0011-public-api-shape.md)).

## Prior Art and Market

Command-line tools that scripts depend on print a stable machine-readable form beside their text.

- **GitHub CLI:** "Some commands support passing the `--json` flag, which converts the output to JSON format", and "The `--json` flag requires a comma separated list of fields to fetch" ([GitHub CLI, formatting](https://cli.github.com/manual/gh_help_formatting)).
- **Cargo:** with `--message-format=json`, Cargo writes one JSON object per line to standard output, and "The `reason` field distinguishes different kinds of messages" ([Cargo, external tools](https://doc.rust-lang.org/cargo/reference/external-tools.html)).
- **Python's `json` module:** with `ensure_ascii` "`True` (the default), the output is guaranteed to have all incoming non-ASCII and non-printable characters escaped" ([Python, `json`](https://docs.python.org/3/library/json.html)).

Printing untrusted text to a terminal is a known weakness.
CWE-150 is a product that "does not neutralize or incorrectly neutralizes special elements that could be interpreted as escape, meta, or control character sequences when they are sent to a downstream component" ([CWE-150](https://cwe.mitre.org/data/definitions/150.html)).
The Trojan Source attack, CVE-2021-42574, uses Unicode bidirectional control characters so that text displays in another order than the one a program reads.
It works because "Compilers and interpreters adhere to the logical ordering of source code, not the visual order" ([Trojan Source](https://trojansource.codes/)), and a filter that strips only C0 and C1 controls lets those characters through.

Exit codes and interrupts follow the shell.
Bash says that "When a command terminates on a fatal signal whose number is N, Bash uses the value 128+N as the exit status", and its own commands return 2 for incorrect usage ([Bash, exit status](https://www.gnu.org/software/bash/manual/html_node/Exit-Status.html)).
Since Python 3.8, an uncaught `KeyboardInterrupt` ends the process "via a SIGINT signal or with the correct exit code such that the calling process can detect that it died due to a Ctrl-C" ([What's New in Python 3.8](https://docs.python.org/3/whatsnew/3.8.html)).

Libraries with a synchronous and an asynchronous form, and libraries that load late, are common.

- **HTTPX** "offers a standard synchronous API by default, but also gives you the option of an async client if you need it", `AsyncClient`, and "supports either `asyncio` or `trio`" ([HTTPX, async support](https://www.python-httpx.org/async/)).
- **PEP 562** lets a module define `__getattr__`, which is called when an attribute is not found, and names "lazy submodule imports" as "Another widespread use case" ([PEP 562](https://peps.python.org/pep-0562/)).
- **SPEC 1**, of the Scientific Python project, recommends lazy loading of submodules and functions.
  It keeps type checkers working through a stub file, since "Type stubs are ignored at runtime, but used by static type checkers" ([SPEC 1](https://scientific-python.org/specs/spec-0001/)).

| Tool | Machine-readable output | Untrusted text | Lazy public names |
| --- | --- | --- | --- |
| GitHub CLI | `--json` with chosen fields | Not covered by the page we read | Not applicable |
| Cargo | One JSON object per line, with a `reason` | Not covered by the page we read | Not applicable |
| SPEC 1 libraries | Not applicable | Not applicable | `__getattr__`, with a stub file for type checkers |
| Provsnap | One ASCII-only JSON object per command | Escaped by one printer, never stripped | `__getattr__`, with names declared under `if TYPE_CHECKING:` |

Provsnap prints one object per command rather than a stream of messages, because each of its commands has one outcome.
It declares its lazy names in the module under `if TYPE_CHECKING:` rather than in a stub, so that one file holds both.
The people who care are continuous-integration users who gate a job on `provsnap verify`, researchers who read the tool's output on a terminal, and pipeline authors who call `provsnap.lock` from a notebook or an async service.

## Considered Options

1. One printer for every byte, escaping and never stripping; one ASCII-only JSON object per command with every member's code; a public API loaded on first use (chosen).
2. Error printing by `typer`, with its rich output.
3. A printer that strips control characters rather than escaping them.
4. A stream of JSON objects, one per event, as Cargo prints.
5. No new public API in this milestone.
6. A root module that imports the engine at load.

Options 2 to 6 each vary the chosen option on one point.

## Decision Outcome

We chose option 1.
One printer for every byte gives the threat model's escaping one place to be tested, so a new message or a new command cannot skip it.
Escaping keeps the information that stripping would lose, and escaping every character outside ASCII in `--json` is the one setting of the encoder that escapes C1, bidirectional, and format controls with nothing left to chance.
Every member's code in the output answers the cost that [ADR 0070](0070-one-order-for-every-error-family.md) names, that an interrupt ranks first, without changing the exit code that scripts read.
`lock` and `verify` in `provsnap` and `provsnap.aio` keep the promise of [ADR 0011](0011-public-api-shape.md), and loading the names on first use keeps `import provsnap` free of the engine, `pyarrow`, `typer`, and plugins.

### Rules

#### Rules We Have Decided

- Only `provsnap.cli` and its submodules import `typer` ([ADR 0012](0012-typer-with-a-cli-contract-test.md)).
- `tests/contract/test_cli_contract.py` runs each command in a subprocess and asserts its exit code and the shape of its `--json` output ([ADR 0012](0012-typer-with-a-cli-contract-test.md)).
- The tool exits with the codes of [ADR 0013](0013-exit-codes-and-error-model.md): the exit code is the code of the one error that the engine's boundary raises, chosen from a group by the order of [ADR 0070](0070-one-order-for-every-error-family.md), and an interrupt exits 130.
- The public API never raises a group of errors; every failure is a typed exception with a stable code ([ADR 0013](0013-exit-codes-and-error-model.md)).
- On failure, the tool prints the code of the error and of every member of the group in its cause, so an interrupt never hides an integrity alarm.
- A `KeyboardInterrupt`, a `SystemExit`, and a cancellation keep their own class in a group's cause, and the tool shows each for what it is, never as a defect.
- Every untrusted string that the tool prints, from a provider, a lock, a recipe, or the name of a file, has its C0 and C1 controls and its Unicode bidirectional and other format controls escaped.
  `--json` output escapes and never strips.
- When the default contact is in use, `lock` prints a one-line notice asking the user to set their own ([ADR 0034](0034-user-agent-with-a-contact-address.md)).
- A run that finds the store lock held waits, after a notice that it waits for another provsnap process ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- `provsnap` exports `lock` and `verify` as synchronous functions, and `provsnap.aio` exports coroutine functions of the same names and parameters ([ADR 0011](0011-public-api-shape.md)).
- `provsnap` exports `lock`, `verify`, `LockResult`, `VerifyReport`, `ProvsnapError`, and `__version__`, and `provsnap.aio` exports the asynchronous `lock` and `verify`.
  The result types let a caller annotate what `lock` and `verify` return, and the root error lets a caller catch every error of provsnap, without importing a private module; `__version__` stays exported as before.
- `provsnap.sources` and `provsnap.testing` exist, and are provisional until 0.1 ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- The synchronous form runs the engine through a blocking portal, and a synchronous call made on one of provsnap's own event-loop threads fails with `api.sync_call_in_event_loop`, which points to `provsnap.aio` ([ADR 0009](0009-anyio-for-concurrency.md)).
- `verify` exits 5 with `verify.absent`, in the drift family, when nothing mismatches and something that the lock's `content` names is absent ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)); a setting that cannot be used fails with `env.setting_unusable`, a usage error, exit 2 ([ADR 0089](0089-a-run-of-the-engine.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the engine milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The engine milestone is built to them meanwhile, and a rule that we change in review changes the code.

- **The commands:**
    - `provsnap lock RECIPE [--output PATH]`, with the ceiling flags of [ADR 0089](0089-a-run-of-the-engine.md) and nothing else in this milestone; the output defaults to `snapshot.lock` in the current directory.
      The engine writes the lock to the output through a temporary file in the same directory and a rename, after the snapshot is in the store.
      So a failure leaves an old file whole, and a run that fails writes no output file.
    - `provsnap verify LOCK [--expect-id ID]` ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
    - `provsnap gc [--grace-days N]`, whose default is the grace period of [ADR 0080](0080-store-lock-gc-and-rebuild.md), 14 days.
    - `provsnap store rebuild`, the rebuild of the catalog that [ADR 0080](0080-store-lock-gc-and-rebuild.md) leaves this milestone to name.
    - `--json` on each, and `provsnap --version`.
- **The entry points:** `pyproject.toml` declares the console script `provsnap = "provsnap.cli:main"`, and `python -m provsnap` runs the same `main`.
  `provsnap/__main__.py` calls `main` only under `if __name__ == "__main__":`, since tests import every module of the package.
- **One printer.**
  `main` runs `typer` without its own exception printing and without rich markup, and catches the usage errors of `typer` itself, so that every byte the tool prints passes one printer; a usage error exits 2.
  The printer escapes C0 and C1 controls, Unicode bidirectional and other format controls (category `Cf`), and lone surrogates as visible escapes, in every string it prints: messages, names, paths, IDs, and provider strings.
- **`--json` is ASCII-only JSON**, every character outside ASCII escaped, and strips nothing.
- **The shape of `--json`:** the tool writes one JSON object to standard output, with `command`, `ok`, `exit_code`, `notices` (a list of strings), the command's result on success, and on failure `error`, with `code`, `message`, and `members`, the codes of every member of the error's group.
  Without `--json`, results go to standard output, and notices and errors to standard error.
- **Members** are printed in the order of [ADR 0070](0070-one-order-for-every-error-family.md); a `KeyboardInterrupt` member prints as `interrupted`, a `SystemExit` as `exit`, and a cancellation as `canceled`.
- **Interrupts.**
  Every command calls the engine through the bridge of [ADR 0009](0009-anyio-for-concurrency.md), which cancels the run on Ctrl-C, waits its grace, and raises the `KeyboardInterrupt` again; a `KeyboardInterrupt` that reaches `main` exits 130.
- **The notices.**
  `lock` prints the notice for the default contact whenever the default contact is in use, whatever hosts the run declares.
  `lock` and `verify` print the store lock's notice when they wait, from the callable that [ADR 0080](0080-store-lock-gc-and-rebuild.md) proposes.
  When a limit group's policy has a note for large runs and the run plans more requests to it than the group's threshold, the tool prints the note once ([ADR 0060](0060-pubchem-rate-and-throttling-status.md)).
  No group that this milestone ships to a run has such a note.
  `gc` and `store rebuild` never wait for the store lock: when a run holds it they fail at once with `store.locked`, exit 7, as [ADR 0080](0080-store-lock-gc-and-rebuild.md) proposes, and the rebuild prints the names it skipped, escaped.
- **A blocked verdict.**
  `lock` records the license verdict in the lock, prints it with its reason codes, and exits 0 whatever the verdict, because the gate applies to `export` and `bundle` only; no command of this milestone exits 3.
- **The codes this milestone adds,** each in the family whose exit code it has and ranked by the order of [ADR 0070](0070-one-order-for-every-error-family.md), beside `verify.absent` and `env.setting_unusable`:
    - `input.file_refused`, usage, exit 2: a recipe, a file that it names, or the lock given to `verify` is reached through a link or is not a regular file, or a recipe's file is over its cap ([ADR 0089](0089-a-run-of-the-engine.md)); a lock over its cap keeps `lock.too_large`.
    - `plan.over_ceiling`, usage, exit 2: a plan over a ceiling ([ADR 0089](0089-a-run-of-the-engine.md)).
    - `plugin.id_conflict`, usage, exit 2: a plugin claims a reserved ID, or two plugins claim one ID ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
    - `plugin.invalid`, usage, exit 2: a plugin's declaration or plan breaks a rule ([ADR 0084](0084-adapter-protocol-and-contract-suite.md)).
    - `verify.unexpected_id`, integrity, exit 4: the lock's snapshot ID is not the one that `--expect-id` names ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
    - `store.table_unreadable`, integrity, exit 4: a stored table cannot be decoded, or its stored description is not the lock's ([ADR 0086](0086-record-set-tables.md)).
    - `store.manifest_mismatch`, integrity, exit 4: a retrieval manifest whose digest or row count is not the lock's, or whose bytes its reader refuses ([ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md)).
- **Messages** hold no ID read from a file, no provider string, and no query value of a URL.
- **The signatures** are `lock(recipe, *, output=None, max_requests=None, max_bytes=None) -> LockResult` and `verify(lock, *, expect_id=None) -> VerifyReport`, with the meanings of the tool's arguments and flags, and the settings read from `os.environ` at the call ([ADR 0089](0089-a-run-of-the-engine.md)).
  `LockResult` holds the snapshot ID, the output path, the verdict with its reason codes, the healed blobs, and the notices.
  `VerifyReport` holds each item with its kind, name, digest, and status.
  `verify` returns the report when the tool would exit 0, and otherwise raises the error that the tool would exit with.
  That error carries the report as an attribute, and can still be built from its message alone, as every error class of provsnap can, since the engine copies errors when it chooses one from a group.
  The functions print nothing.
- **One engine for both.**
  The synchronous and asynchronous forms call the engine's own entry points, which the tool calls too; `gc` and the rebuild have entry points there that stay private.
  The private entry point of `lock` also takes the environment, the store's run options, and the sort's memory limit.
  So process tests can stop a run at each step of a write, its creates, syncs, renames, links, and catalog statements, as the store's process tests do.
  The asynchronous form runs in the caller's event loop, on `asyncio` or `trio`, and each form raises one error, never a group.
- **Loaded on first use.**
  `provsnap/__init__.py` and `provsnap/aio.py` declare their names under `if TYPE_CHECKING:`, and load each on first use through a module `__getattr__` ([PEP 562](https://peps.python.org/pep-0562/)) that calls `import_module` with literal names.
  So `import provsnap` and `import provsnap.aio` import neither `pyarrow`, `typer`, the engine, nor any plugin.
  `__version__` stays a plain attribute, read at load from the distribution's metadata; the network edge and the run journal read it.
- **The surface is held fixed:** each public module's `__all__` equals a list committed in its test, as the Confirmation of [ADR 0011](0011-public-api-shape.md) suggests.
  `provsnap` holds its six exported names, and `provsnap.aio` holds `lock` and `verify`.

### Consequences

- Good: a provider string, a lock, or the name of a file cannot move the cursor, rewrite a line, or reorder text on the terminal, in text or in `--json`.
  Every byte passes one printer, which a test can feed every kind of control.
- Good: a script reads one JSON object with the exit code and every member's code, and a person sees the same codes in the text.
- Good: an interrupt that cuts short a run with an integrity failure still shows the integrity code, while the exit code stays 130 for the shell.
- Good: a notebook user calls `provsnap.lock` and `provsnap.verify` with the tool's meanings, and an async service calls `provsnap.aio`, on `asyncio` or `trio`.
- Good: `import provsnap` loads no engine, `pyarrow`, `typer`, or plugin, so importing the pure core stays light.
- Bad: escaped text is harder to read than the original when a string legitimately holds a right-to-left mark or a non-ASCII letter, and `--json` shows every non-ASCII letter as an escape.
- Bad: `lock` exits 0 on a blocked verdict, so a script that must not proceed with restricted data reads the verdict from `--json`, not from the exit code.
- Bad: three more public names, `LockResult`, `VerifyReport`, and `ProvsnapError`, join the surface that the deprecation policy of [ADR 0011](0011-public-api-shape.md) covers.
- Neutral: names loaded on first use fail at first use rather than at import when an installation is broken, and the import test catches that in the gate.
- Risk: a new message that bypasses the printer, for example a library's own warning written to standard error, would print without escapes.
  The printer's tests and the contract test's fixtures in each path and string would show it only where they look.
- Risk: the shape of `--json` becomes a contract that scripts depend on; the contract test holds it fixed, and a change goes through the deprecation policy after 0.1.

### Confirmation

The engine milestone's tests check these rules on `dev`, those proposed for approval among them.

- `tests/contract/test_cli_contract.py` is to run each command in a process and assert its exit code and the shape of its `--json`, with one case for each exit code that the milestone can reach, 0, 1, 2, 4, 5, 6, 7, and 130.
  A group that holds an interrupt and an integrity error is to exit 130 and print both codes.
  The notice for the default contact is to be printed with the default contact and not with another.
  The escape, carriage return, and bell characters, U+202E, and U+2066 in a recipe's path, an output path, an ID file's name, and a lock's path are to print escaped in text and in `--json`.
- The printer's unit tests, under `tests/unit/cli/`, are to take the same characters as provider strings, the fixture's notes among them, and as strings from a lock.
- `tests/unit/core/test_errors.py` and `tests/unit/net/test_errors.py` walk every code and are to find each new code once with its exit code, and one test per code is to raise it through the tool with its exact code.
- A test in a child process is to check that `import provsnap` and `import provsnap.aio` leave `pyarrow`, `typer`, the engine, the tool, and a test plugin's module out of `sys.modules`.
- `tests/unit/engine/test_api.py` is to check that `provsnap.lock` and `provsnap.aio.lock` give the tool's snapshot ID on `asyncio` and `trio`, and that each raises one error and never a group.
  It is also to check that the synchronous form called from one of provsnap's own event-loop threads fails with `api.sync_call_in_event_loop`.
  And a synchronous call from a thread that runs an event loop provsnap did not start, such as a notebook's, is to work ([ADR 0009](0009-anyio-for-concurrency.md)).
- `tests/contract/test_public_api.py` is to compare the `__all__` of `provsnap`, `provsnap.aio`, and `provsnap.sources` with committed lists.
- The milestone's review package shows the tests failing with each control disabled:
    - A printer that passes strings through, and one that escapes C0 only.
    - A tool that prints the top error's code only, and one that prints an interrupt member as an internal error.
    - A notice never printed.
    - A `provsnap/__init__.py` that imports the engine at load.

## Pros and Cons of the Options

### One Escaping Printer, One JSON Object, and a Public API Loaded on First Use

The rules above.

- Good, because every byte passes one place that the tests feed every kind of control.
- Good, because every member's code reaches the user and the script.
- Good, because the promised API arrives without making `import provsnap` heavy.
- Bad, because escaped text and ASCII-only JSON are harder to read for strings that hold non-ASCII text on purpose.

### Typer Printing Its Own Errors

Let `typer` print usage errors and exceptions with its rich output.

- Good, because it needs no code of ours and its output is pleasant to read.
- Bad, because its exceptions can show local variables ([Typer, exceptions](https://typer.tiangolo.com/tutorial/exceptions/)), which could carry a secret, and its output would bypass the escaping printer.

### Stripping Control Characters

Remove control characters from every printed string, as the threat model first worded it.

- Good, because the output is plain.
- Bad, because the user cannot see that a string held a control, and stripping only C0 and C1 lets bidirectional controls through; the threat model requires that `--json` escape and never strip.

### A Stream of JSON Events

Print one JSON object per event, as Cargo does.

- Good, because a long run could report its progress.
- Bad, because each command of this milestone has one outcome, and a script would have to find the last object to read it.

### No New Public API in This Milestone

Keep the entry points private until a later milestone.

- Good, because a provisional API cannot be depended on too early.
- Bad, because [ADR 0011](0011-public-api-shape.md) says that the public API arrives in this milestone, and we decided to keep that promise.

### A Root Module That Imports the Engine at Load

Import the engine in `provsnap/__init__.py`, as many libraries import their submodules.

- Good, because the names would be plain attributes, simpler for tools that read modules.
- Bad, because every import of the pure core would load the engine, `pyarrow`, and through discovery perhaps a plugin, since every provsnap import runs the root module.

## Open Questions and Further Research

- Should `--json` print non-ASCII letters as themselves once their safety is certain, and escape only controls?
  A survey of how users' scripts read the output, and of which JSON readers mishandle escapes, would tell us whether the readability is worth the risk (research priority: low).
- Do continuous-integration users want `lock` to exit nonzero on a blocked verdict, through a flag?
  Our design gates only `export` and `bundle`; early users' pipelines would tell us whether a flag such as `--fail-on-blocked` earns its place (research priority: medium).
- Should long commands report progress, as a stream of events in `--json` or as lines on standard error?
  The RCSB adapter's runs will be the first long ones, and their users' needs would decide (research priority: low).
- What does `provsnap.testing` export, and how much of its fake context is promised?
  [ADR 0084](0084-adapter-protocol-and-contract-suite.md) settles the first answer, and one third-party adapter written against it before 0.1 would test it (research priority: medium).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): the rule under which this record's proposed part awaits approval.
- [ADR 0009](0009-anyio-for-concurrency.md): the bridge that runs the engine for a synchronous call and cancels it on an interrupt.
- [ADR 0011](0011-public-api-shape.md): the public API, which arrives in this milestone.
- [ADR 0012](0012-typer-with-a-cli-contract-test.md): `typer` confined to `provsnap.cli`, and the contract test.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes and the error model.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the protocol and plugins, provisional until 0.1.
- [ADR 0034](0034-user-agent-with-a-contact-address.md): the default contact, whose use the notice reports.
- [ADR 0060](0060-pubchem-rate-and-throttling-status.md): the note for large runs that the tool prints.
- [ADR 0070](0070-one-order-for-every-error-family.md): the order of a group, and the printing of every member's code.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the store lock's notice, `gc`, and the rebuild that this record names.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): the plugin codes and `provsnap.testing`.
- [ADR 0086](0086-record-set-tables.md): the tables whose failure `store.table_unreadable` names.
- [ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md): what `verify` checks, its `--expect-id`, and its exit codes.
- [ADR 0089](0089-a-run-of-the-engine.md): the run that `lock` starts, its ceiling flags, and its settings.

## References

1. [Exceptions and Errors](https://typer.tiangolo.com/tutorial/exceptions/).
   Typer project, Typer documentation.
   Accessed 2026-12-07.
2. [Formatting](https://cli.github.com/manual/gh_help_formatting).
   GitHub, GitHub CLI manual.
   Accessed 2026-12-07.
3. [External tools](https://doc.rust-lang.org/cargo/reference/external-tools.html).
   The Cargo Book, Rust project.
   Accessed 2026-12-07.
4. [`json`: JSON encoder and decoder](https://docs.python.org/3/library/json.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-12-07.
5. [CWE-150: Improper Neutralization of Escape, Meta, or Control Sequences](https://cwe.mitre.org/data/definitions/150.html).
   MITRE, Common Weakness Enumeration.
   Accessed 2026-12-07.
6. [Trojan Source](https://trojansource.codes/).
   Nicholas Boucher and Ross Anderson, University of Cambridge.
   Accessed 2026-12-07.
7. [Exit Status](https://www.gnu.org/software/bash/manual/html_node/Exit-Status.html).
   Free Software Foundation, Bash Reference Manual, Bash 5.3.
   Accessed 2026-12-07.
8. [What's New in Python 3.8](https://docs.python.org/3/whatsnew/3.8.html).
   Python Software Foundation.
   Accessed 2026-12-07.
9. [Async Support](https://www.python-httpx.org/async/).
   Encode, HTTPX documentation.
   Accessed 2026-12-07.
10. [PEP 562: Module `__getattr__` and `__dir__`](https://peps.python.org/pep-0562/).
    Ivan Levkivskyi, Python 3.7.
    Accessed 2026-12-07.
11. [SPEC 1: Lazy Loading of Submodules and Functions](https://scientific-python.org/specs/spec-0001/).
    Scientific Python project.
    Accessed 2026-12-07.
