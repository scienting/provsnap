# ADR 0028: Lock Versioning and Strict Reading

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Every released lock version stays readable and verifiable by every later provsnap release, a lock is never migrated, and `lock_version` fixes the whole hashing scheme and structure.
Closed vocabularies grow by decision record within a version.
Beyond versioning, every lock is read as hostile input, through fixed steps in a fixed order.
The steps are a size cap, strict UTF-8, a JSON parser that rejects duplicate keys and non-finite or out-of-range numbers, the `snapshot_id` check, and strict model validation.
We chose both parts because locks are meant to be cited and verified for years, and because two readers that see different values in one lock would defeat verification.

## Context and Problem Statement

Locks are meant to be cited in papers and deposited with a digital object identifier (DOI), so a lock written today must still verify years from now.
A lock that no longer verifies stops being a record anyone can check, which is the point of the lock ([ADR 0002](0002-the-lockfile-is-the-product.md)).
Our first design said that readers accept the current and the previous `lock_version`, so after two version changes provsnap could no longer verify a lock from 0.1.
The same design mixed digest formats, with a `sha256:` prefix on the snapshot ID and bare hex elsewhere, and it named the hash algorithm in field names with no stated way to change it.

A second problem lies in parsing.
Provsnap treats every lock as hostile input, and JSON leaves room for two readers to disagree.
RFC 8259 says that "The names within an object SHOULD be unique", calls the behavior of software that receives duplicate names "unpredictable", and notes that "Many implementations report the last name/value pair only" ([RFC 8259](https://www.rfc-editor.org/rfc/rfc8259)).
Python's `json` module "ignores all but the last name-value pair for a given name", and "by default, this module accepts and outputs `Infinity`, `-Infinity`, and `NaN` as if they were valid JSON number literal values" ([Python's JSON module documentation](https://docs.python.org/3/library/json.html)).
RFC 8259 says that such values "are not permitted".
In our own tests, `pydantic` also accepted an object with a duplicate key and kept the last value.
Two readers can then see different values in one lock, which opens a parser-differential attack on a signed lock.
Bishop Fox surveyed "49 parsers" in a security blog post, not a peer-reviewed study, and showed such an attack, where one service kept the first of two duplicate keys and another kept the last ([Bishop Fox 2022](https://bishopfox.com/blog/json-interoperability-vulnerabilities)).

## Decision Drivers

- A lock cited in a paper can be verified by any later release, and its IDs never change.
- One version number states exactly which digest rules and structure apply.
- Adding a new member to a closed vocabulary does not force a new lock version.
- A reader that meets something it does not know says so by name, and never guesses.
- No two conforming readers accept one lock with different values.
- Reading has a bounded cost, whatever the input.
- One digest format everywhere, which a pattern can check.

## Prior Art and Market

Package lockfiles version their formats, and their readers keep reading old ones.
npm documents `lockfileVersion` as "An integer version", with version 2 "Backwards compatible to v1 lockfiles" and version 3 backward compatible with npm `v7` ([npm docs](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json)).
Cargo's lockfile has passed through versions 1 to 4; new lockfiles use `V4` by default starting in Cargo 1.83, and "If an old version of lockfile already exists, it will stay as-is" ([Cargo `ResolveVersion`](https://doc.rust-lang.org/stable/nightly-rustc/cargo/resolver/enum.ResolveVersion.html)).
A package lockfile can be regenerated whenever the tool changes, because nothing cites its bytes; a provsnap lock cannot, because its bytes define the IDs that papers cite.
We keep Cargo's rule that an existing file stays as it is, and drop the regeneration.

Other long-lived file formats go further than package lockfiles: they commit to reading every old version.
SQLite's file format "has been fully backwards compatible" since version 3.0.0 in 2004, and "the SQLite developers are committing to supporting those files for decades into the future" ([SQLite](https://www.sqlite.org/formatchng.html)).
That is the commitment we make for every released lock version.

Schema evolution in Protocol Buffers takes a lenient stance on unknown content.
"Proto3 messages preserve unknown fields", and when a message gains a field, "old binaries simply ignore the new field when parsing".
A deleted field's number must be reserved so that future users of a `.proto` file cannot "accidentally reuse the number" ([Protocol Buffers](https://protobuf.dev/programming-guides/proto3/)).
Ignoring unknown content suits a message format, where an old reader should keep working.
The same habit does not suit a lock, where an old reader that ignored an unknown member could verify a lock it does not understand.

RFC 9413 argues the same point for protocols.
"Tolerating unexpected input instead conceals problems", which makes them harder, and possibly impossible, to fix later, and "Intolerance toward violations of specification improves feedback for new implementations in particular" ([RFC 9413](https://www.rfc-editor.org/rfc/rfc9413)).
For JSON specifically, I-JSON requires that "Objects in I-JSON messages MUST NOT have members with duplicate names" and that messages "MUST be encoded using UTF-8".
It allows receivers "to reject or otherwise disregard messages that do not conform" ([RFC 7493](https://www.rfc-editor.org/rfc/rfc7493)).
One of Bishop Fox's recommendations to the authors of JSON parsers is: "Generate fatal parse errors on duplicate keys" ([Bishop Fox 2022](https://bishopfox.com/blog/json-interoperability-vulnerabilities)).

The table compares how each format reads old versions and treats unknown content.

| Format | How versions are read | Unknown content | Old files rewritten? |
| --- | --- | --- | --- |
| npm `package-lock.json` | Newer npm reads older versions it documents as compatible | Not stated in the cited docs | Not stated in the cited docs |
| `Cargo.lock` | Newer Cargo reads older versions | Not specified in the cited docs | No, an existing file "will stay as-is" unless Cargo rewrites it for another reason |
| SQLite database file | Every release reads every file since 3.0.0 | Not applicable | No |
| Protocol Buffers | Old and new readers interoperate | Preserved and ignored | No |
| I-JSON | One format | Receivers may reject nonconforming messages | No |
| Provsnap lock | Every later release reads every released version | Rejected by name | Never |

The last row, permanent and strict reading, serves those who cite a lock and those who rely on its verification.
They are authors and journals that deposit locks with a DOI, and the companies that would buy independent verification of a claim years after it was made.

## Considered Options

1. Every released version readable forever, no migration, one version per hashing scheme and structure, vocabularies that grow within a version, and a strict reader (chosen).
2. Readers that accept the current and the previous version, as we first planned.
3. A migration tool that rewrites old locks to the current version.
4. A new lock version for every addition to a closed vocabulary.
5. Reading locks with the standard `json` module and `pydantic` alone.

## Decision Outcome

We chose option 1.
Options 2 and 3 let a lock from 0.1 stop verifying or change its IDs, and verifying it forever with the same IDs is the first driver.
A new lock version for every vocabulary addition would spend version numbers; growing vocabularies within a version keeps them for changes that alter digests or structure.
Reading with the standard library alone leaves parsing open, and the strict reader is the only option under which no two conforming readers accept one lock with different values.

### Rules

- Every released lock version stays readable and verifiable by every later provsnap release.
  Provsnap writes only the current version.
- One golden lock for each version stays in the test suite permanently, and is verified in every test environment.
- A lock is never migrated, because rewriting it would change its IDs.
- `lock_version` fixes the whole hashing scheme and the structure of the lock.
  A change to either, including a new hash algorithm, is a new lock version.
- Closed vocabularies, such as the field roles, grow by decision record within lock version 1.
  An addition changes no digest, so every lock and table that was valid stays valid, with the same digests.
  No default changes this way, so an unchanged recipe keeps its snapshot ID.
- A version 1 reader that meets a vocabulary member it does not know rejects the value and names the member.
- Every digest is written as `sha256:` followed by 64 lowercase hexadecimal digits, and readers check it against that pattern.
- Reading a lock takes these steps, in this order:
    1. A size cap.
    2. Strict UTF-8, with no byte-order mark.
    3. A JSON parser that rejects duplicate keys, non-finite numbers, out-of-range integers, and nesting beyond a depth cap.
    4. A check that `snapshot_id` is the digest of the parsed `content`.
    5. Model validation with `extra="forbid"` ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).
- The lock specification sets the size cap and the depth cap ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- An unknown `lock_version` is a usage error, with exit code 2 ([ADR 0013](0013-exit-codes-and-error-model.md)).
- Beyond parsing, a reader rejects a lock that lists an unverified or conflicting license while its verdict lacks the `unverified` reason code, so such a lock can never claim `ok`.

### Consequences

- Good: a lock cited in a paper can be verified by any later provsnap release, and its IDs never change.
- Good: a new role, such as the `measurement` role planned for 0.2, needs no lock version 2.
  An older reader rejects a lock that uses it by naming the unknown member, not by reporting an unsupported version.
- Good: a lock with a duplicate key, a `NaN`, or an out-of-range integer is rejected at the parse step, before its IDs are checked, so no two readers accept it with different values.
- Good: the cost of reading is bounded before any value is used.
  The current draft of the specification sets the size cap at 64 MiB and the depth cap at 32 levels of arrays and objects.
- Bad: each released lock version needs a reader that we maintain for good, and its golden lock keeps that reader tested.
- Bad: some changes do need a new lock version.
  Lock version 1 stores one licensing verdict, for redistribution of the whole set as one merged dataset, and a verdict for each of several modes would need new members ([ADR 0030](0030-license-engine.md)).
- Bad: a strict reader rejects locks that a lenient tool would have written, such as one with uppercase hex or an unsorted array, so any third-party writer must follow the specification exactly.
- Neutral: the specification of lock version 1 is still subject to approval.
  No lock version is released before 0.1, so a change to it breaks no published lock.
- Risk: an addition to a vocabulary could be made carelessly, for example by changing the meaning of an existing member.
  The draft specification forbids removing a member or changing its meaning, and the golden lock and the known-answer vectors would fail if an addition changed any digest.

### Confirmation

- `tests/unit/core/test_reader.py` covers each reading step: the 64 MiB size cap, UTF-8 with no byte-order mark, the strict JSON parser, the integer version, and the rejection of another version.
  It also covers the checks of the snapshot ID and the licensing ID, and the order of the checks.
- The known-answer vectors include the `read-*` cases for each rejected form, which the blind verifier in `tests/oracle/` checks independently ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- `pixi run golden-ids`, which the local gate runs, checks that every test environment writes the same lock from the fixtures in `tests/golden/` and fails on any difference ([ADR 0041](0041-pixi-environments-and-dependency-floors.md), [ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
  That task tests writing, not reading: no committed golden lock is yet read through the reader.
  The permanent golden lock for version 1, read and verified in every environment, is not in the suite yet.
  Lock version 1 stays a draft until 0.1, so no released version needs one before then.
- `tests/unit/core/test_licensing.py` and `tests/unit/core/test_licensing_vectors.py` cover the licensing verdict, including the `unverified` reason code.

## Pros and Cons of the Options

### Every Released Version Readable Forever, with a Strict Reader

Readers keep every released version, write only the current one, never migrate, and read every lock through fixed strict steps.

- Good, because a cited lock verifies forever with its original IDs.
- Good, because vocabulary growth needs no version change and no digest changes.
- Good, because the strict parser closes the duplicate-key and non-finite-number routes to a parser-differential attack.
- Bad, because every released version's reader must be maintained for good.
- Bad, because writers outside provsnap must follow the specification exactly.

### Readers That Accept the Current and the Previous Version

A reader handles two versions, and older locks need an older provsnap.

- Good, because only two readers need maintenance at a time.
- Bad, because after two version changes provsnap could no longer verify a lock from 0.1.
- Bad, because a lock cited in a paper must keep verifying for as long as the paper is read.

### A Migration Tool That Rewrites Old Locks

Old locks are converted to the current version when read.

- Good, because only one reader is needed.
- Bad, because rewriting changes a lock's IDs, which defeats citation.

### A New Lock Version for Every Vocabulary Addition

Every new role, reason code, or record set kind bumps `lock_version`.

- Good, because a version number would name the exact vocabulary.
- Bad, because the role planned for 0.2 would then have meant lock version 2.
- Bad, because an older reader would report an unsupported version for a lock whose digests follow rules that it knows.

### Reading Locks with the Standard `json` Module and `pydantic` Alone

Parse with the standard library and validate with the models.

- Good, because it needs no extra code.
- Bad, because both keep the last of two duplicate keys, while another parser may keep the first.
- Bad, because `json` accepts `NaN` and `Infinity`, which RFC 8259 does not permit.

## Open Questions and Further Research

- Will independent implementations of the lock reader, in other languages, agree with ours on every rejected form?
  A differential test of the known-answer vectors against several JSON parsers, in the manner of the Bishop Fox survey, would show which parsers need extra checks and would strengthen the specification (research priority: high).
- How should a lock version be retired, if ever, given that we promise to read every released version forever?
  We would study how long-lived formats such as SQLite manage this, and write the policy before lock version 2 exists (research priority: medium).
- Are the size cap of 64 MiB and the depth cap of 32 right for the largest realistic locks?
  A measurement of lock sizes for the largest selections that users make, such as long PubChem ID lists, would tell us whether the cap must rise in a later version (research priority: medium).
- Should a signed lock carry its signature in a detached file or inside the lock, given the strict reading order?
  The answer affects where a parser-differential attack could still hide, and needs a review of signing formats before signatures ship (research priority: medium).

## Related Decisions

- [ADR 0002](0002-the-lockfile-is-the-product.md): the lock is the product, and an old lock must keep verifying.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict, frozen models that validate a lock after parsing.
- [ADR 0013](0013-exit-codes-and-error-model.md): an unknown `lock_version` exits with code 2.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification sets the caps, and the blind verifier checks the reading steps.
- [ADR 0018](0018-canonical-json-and-number-domain.md): the number domain that the parser enforces.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): the reason codes, one of the closed vocabularies that grow within lock version 1.
- [ADR 0030](0030-license-engine.md): the licensing verdict and its `unverified` reason code.

## References

1. [RFC 8259: The JavaScript Object Notation (JSON) Data Interchange Format](https://www.rfc-editor.org/rfc/rfc8259).
   T.
   Bray, Ed., IETF, December 2017.
   Accessed 2026-11-28.
2. [json: JSON encoder and decoder](https://docs.python.org/3/library/json.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
3. [An Exploration of JSON Interoperability Vulnerabilities](https://bishopfox.com/blog/json-interoperability-vulnerabilities).
   Bishop Fox, page dated December 27, 2022.
   Accessed 2026-11-28.
4. [package-lock.json](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json).
   npm documentation, CLI version 10.9.11.
   Accessed 2026-11-28.
5. [ResolveVersion in cargo::resolver](https://doc.rust-lang.org/stable/nightly-rustc/cargo/resolver/enum.ResolveVersion.html).
   The Cargo team, internal API documentation.
   Accessed 2026-11-28.
6. [File Format Changes in SQLite](https://www.sqlite.org/formatchng.html).
   SQLite.
   Accessed 2026-11-28.
7. [Language Guide (proto 3)](https://protobuf.dev/programming-guides/proto3/).
   Google, Protocol Buffers documentation.
   Accessed 2026-11-28.
8. [RFC 9413: Maintaining Robust Protocols](https://www.rfc-editor.org/rfc/rfc9413).
   M.
   Thomson and D.
   Schinazi, IETF, June 2023.
   Accessed 2026-11-28.
9. [RFC 7493: The I-JSON Message Format](https://www.rfc-editor.org/rfc/rfc7493).
   T.
   Bray, Ed., IETF, March 2015.
   Accessed 2026-11-28.
