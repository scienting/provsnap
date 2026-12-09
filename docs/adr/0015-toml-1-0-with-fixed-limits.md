# ADR 0015: TOML 1.0 on Every Interpreter, with Fixed Limits

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

A recipe is TOML 1.0.0 on every supported interpreter: the four syntax additions of TOML 1.1.0 are rejected.
Four limits are decided by the text, never by a setting or a limit of the interpreter: 64-bit integers, no float that overflows to infinity, values nested at most 32 deep, and keys of at most 32 parts.
Provsnap enforces these rules with its own checks and no new dependency, and a recipe that breaks one is invalid input, with exit code 2.
The reason is the standard library's TOML parser, which changed version in Python 3.15 and has limits that depend on the interpreter: without these rules, one recipe could give a lock on one interpreter and an error on another.

## Context and Problem Statement

Recipes are TOML files read with the standard library's `tomllib` ([ADR 0014](0014-toml-recipes.md)), and provsnap supports Python 3.12 to 3.15 ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
The `tomllib` of Python 3.15 reads TOML 1.1.0, while that of Python 3.12 to 3.14 reads TOML 1.0.0.
The Python 3.12 documentation says the module parses "TOML 1.0.0" ([Python 3.12, tomllib](https://docs.python.org/3.12/library/tomllib.html)), and the Python 3.15 documentation says "TOML 1.1.0", with the note "Added TOML 1.1.0 support" in 3.15 ([Python 3.15, tomllib](https://docs.python.org/3.15/library/tomllib.html); [What's New In Python 3.15](https://docs.python.org/3.15/whatsnew/3.15.html)).
TOML 1.1.0 was released on 2025-12-18, almost five years after TOML 1.0.0 of 2021-01-11 ([TOML changelog](https://github.com/toml-lang/toml/blob/main/CHANGELOG.md)), and Python 3.15.0 was released on 2026-10-09 ([PEP 790](https://peps.python.org/pep-0790/)).
Each of three implementations that we tested (the product, the independent verifier of [ADR 0016](0016-normative-specification-and-blind-verifier.md), and the generator of the known-answer vectors) accepted under Python 3.15 a recipe that it rejected under Python 3.12.

TOML 1.1.0 changed the syntax in four ways ([TOML changelog](https://github.com/toml-lang/toml/blob/main/CHANGELOG.md)):

- Newlines and trailing commas are allowed in inline tables, which TOML 1.0.0 forbids ("No newlines are allowed between the curly braces unless they are valid within a value", [TOML v1.0.0](https://toml.io/en/v1.0.0)).
- Basic strings gain the `\xHH` escape for code points up to 255.
- Basic strings gain the `\e` escape for the escape character.
- The seconds of a time or a date-time become optional, so `dt = 2010-02-03 14:15` is valid.

Python describes the 3.15 change as "backwards compatible", meaning that "all valid TOML 1.0.0 documents are parsed the same way" ([What's New In Python 3.15](https://docs.python.org/3.15/whatsnew/3.15.html)).
That claim holds for valid documents, and the reverse does not: 3.15 accepts text that 3.12 rejects, so the set of valid recipes would depend on the interpreter.

Some of the limits of `tomllib` also depend on the interpreter rather than on the text:

- It accepts integers beyond 64 bits, although TOML 1.0.0 requires an error for an integer that 64 bits cannot hold.
  The longest integer that it converts depends on a setting of the interpreter.
  `tomllib` converts a matched integer with `int(match.group(), 0)` ([CPython `_re.py`](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_re.py)).
  CPython limits decimal conversions to a configurable number of digits, 4300 by default, and raises `ValueError` beyond it, while hexadecimal, octal, and binary conversions are unlimited ([Python, integer string conversion length limitation](https://docs.python.org/3.12/library/stdtypes.html#int-max-str-digits)).
- It reads a float such as `1e400` as an infinity.
- How deeply nested arrays and inline tables it can read depends on the interpreter's recursion limit and on the call stack.
  The parser reads nested values by recursion: `parse_value` calls `parse_array` or `parse_inline_table`, which call `parse_value` again for each element ([CPython `_parser.py`](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_parser.py)).
  The recursion limit "prevents infinite recursion from causing an overflow of the C stack" and "can be set" by a program ([Python, the recursion limit](https://docs.python.org/3/library/sys.html#sys.setrecursionlimit)).
- It caps the parts of a dotted key at the recursion limit in force when the module is imported, and it raises a raw `RecursionError` for a key above about 1,000 parts.
  The source sets `MAX_KEY_PARTS = sys.getrecursionlimit()` at import and raises `RecursionError` for a longer key ([CPython `_parser.py`](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_parser.py)).

We checked these behaviors again on 2026-11-28 under CPython 3.12.16, 3.13.18, 3.14.10, and 3.15.2, each with the default recursion limit of 1,000.
On all four, `tomllib.loads` read `a = 9223372036854775808` (2^63) as an integer, read `a = 1e400` as `inf`, raised `ValueError` rather than `TOMLDecodeError` for an integer of 5,000 digits, and raised `RecursionError` for a key of 1,200 parts.
Only 3.15 accepted an inline table with a trailing comma and the `\x61` escape.

Beyond CPython, the ecosystem around TOML is moving to 1.1.
The toml-test suite is "Compatible with TOML versions v1.0 and v1.1" and keeps separate file lists for each version, noting that "the 1.0 tests contain a test that trailing commas in tables are invalid, but in 1.1 this should be considered valid" ([toml-test](https://github.com/toml-lang/toml-test)).
Tomli, the library from which `tomllib` was taken ([PEP 680](https://peps.python.org/pep-0680/)), added "TOML v1.1.0 compatibility" in 2.4.0 ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)), and pixi "supports TOML 1.1" in `pixi.toml` ([pixi manifest](https://pixi.sh/latest/reference/pixi_manifest/)).

## Decision Drivers

- A recipe has the same outcome, the same lock or the same error, on every supported interpreter.
- The outcome never depends on an interpreter setting, such as the recursion limit or the integer-conversion limit, or on how deep the call stack is.
- Every valid recipe stays readable by tools that know only TOML 1.0, including a verifier written in another language.
- No new runtime dependency.
- A text that breaks a limit is reported as invalid input, never as a crash or a raw `RecursionError`.
- The nesting and key-part caps lie far above the depth of the recipe model, so a recipe that follows the model never reaches them.

## Prior Art and Market

TOML parsers and test suites treat these limits as implementation choices, and they choose differently.

| Reader or suite | TOML version | Integers | Nesting of values | Parts of a key |
| --- | --- | --- | --- | --- |
| CPython `tomllib`, 3.12 to 3.14 | 1.0.0 ([Python docs](https://docs.python.org/3.12/library/tomllib.html)) | Python `int`; decimal text limited by the interpreter's digit limit ([Python docs](https://docs.python.org/3.12/library/stdtypes.html#int-max-str-digits)) | Bounded by recursion ([CPython source](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_parser.py)) | The recursion limit at import ([CPython source](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_parser.py)) |
| CPython `tomllib`, 3.15 | 1.1.0 ([Python docs](https://docs.python.org/3.15/library/tomllib.html)) | As above | As above | As above |
| Tomli 2.4 and later | 1.1.0 ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)) | Not stated in the changelog | 400, from 2.5.0, to stop binaries built with mypyc from crashing "in constrained environments" ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)) | Limited "to address quadratic time complexity" from 2.4.1 ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)) |
| toml-test | 1.0 and 1.1 ([toml-test README](https://github.com/toml-lang/toml-test)) | `int64` "should" be supported "but is not mandatory" ([`long.toml`](https://github.com/toml-lang/toml-test/blob/main/tests/valid/integer/long.toml)) | Recommends a limit: "A limit of 128 or 256 should be more than enough" ([toml-test README](https://github.com/toml-lang/toml-test)) | The same recommendation covers dotted keys ([toml-test README](https://github.com/toml-lang/toml-test)) |
| Provsnap recipes | 1.0.0 by rule | −2^63 to 2^63 − 1 by rule | 32 by rule | 32 by rule |

The toml-test suite, the shared conformance suite for TOML parsers ([toml-test](https://github.com/toml-lang/toml-test)), leaves exactly these points open.
Its README says that "TOML does not mandate a specific integer or float size, but recommends `int64` and `float64`", and that implementations may skip those tests.
On 2026-11-28 its `tests/invalid/integer` directory held 43 files, none of which tests an integer outside the 64-bit range ([toml-test `tests/invalid/integer`](https://github.com/toml-lang/toml-test/tree/main/tests/invalid/integer)).
A parser can pass toml-test and still disagree with another on a large integer, a deep array, or a long key.

Other formats that provsnap reads state such limits too.
RFC 8259 lets a JSON implementation "set limits on the maximum depth of nesting" and "on the range and precision of numbers" ([RFC 8259](https://www.rfc-editor.org/rfc/rfc8259)).
The lock specification uses that latitude: it caps the nesting of every JSON text it reads at 32, so that no implementation fails by exhausting its stack ([ADR 0016](0016-normative-specification-and-blind-verifier.md)), and it bounds the integers of a lock ([ADR 0018](0018-canonical-json-and-number-domain.md)).
A recipe's TOML gets the same cap of 32, counted the same way.

The version rule and the caps serve two groups of people.
For the people who evaluate provsnap, the point is reproducibility across machines: a recipe that works on a colleague's Python 3.15 laptop must also work, or fail with the same message, on a cluster that runs Python 3.12.
For a third party who writes a verifier in another language, the point is that the rules refer only to the text, so that party can implement them without knowing anything about CPython.

## Considered Options

1. TOML 1.0.0 on every interpreter, with four limits decided by the text, enforced by provsnap's own checks (chosen).
2. Allowing TOML 1.1.0.
3. Accepting whatever the installed TOML library accepts.
4. Reading a float that overflows as `inf`.
5. A cap on the depth of the whole parsed document, which would count dotted keys too.
6. A third-party TOML 1.0.0 parser.

Options 4 and 5 are alternatives to single rules within the chosen option.

## Decision Outcome

Chosen option: TOML 1.0.0 on every interpreter, with four limits decided by the text, enforced by provsnap's own checks.
It is the only option under which a recipe has one outcome on every supported interpreter without a new dependency.

### Rules

- A recipe is TOML 1.0.0 on every supported interpreter.
  Text that TOML 1.0.0 does not allow is rejected, whatever version of TOML the installed parser reads.
- The four syntax additions of TOML 1.1.0 are rejected:
    - A newline, or a comma after the last pair, inside an inline table.
    - The `\xHH` escape in a basic string.
    - The `\e` escape in a basic string.
    - A time or a date-time without seconds.
- Inside a comment or a literal string, those four forms are ordinary text and are accepted.
- Four limits are decided by the text itself, never by a conversion or by a limit of the interpreter:
    - An integer is from −2^63 to 2^63 − 1, and an integer outside that range is rejected, however long its text is.
    - A float written with digits whose nearest value is an infinity is rejected, so `1e400` is not `inf`.
      The literal values `inf` and `nan`, with or without a sign, are TOML 1.0.0 and pass.
    - Arrays and inline tables nest at most 32 deep within one value, where an array or inline table that is the value of a key is at depth 1.
      Dotted keys and table headers do not count toward this limit, because they nest no value.
    - A dotted key or a table header has at most 32 parts, a cap checked before the TOML library runs.
      This cap holds for license registries as well as for recipes.
- Lowercase `t` and `z` are accepted in RFC 3339 timestamps.
  RFC 3339 says that "the 'T' and 'Z' characters in this syntax may alternatively be lower case 't' or 'z'" ([RFC 3339](https://www.rfc-editor.org/rfc/rfc3339)), so no valid RFC 3339 timestamp is rejected for its letter case.
  The letter-case rule governs timestamps written in RFC 3339 form, such as those that sources supply ([ADR 0025](0025-date-window-semantics.md)), and a space in place of the `T` is not that form, so it is rejected.
  A recipe's TOML date-times already accept lowercase `t` and `z` under TOML 1.0.0, whose grammar, written in ABNF (Augmented Backus-Naur Form), comments its delimiter rule "T, t, or space" ([TOML v1.0.0 ABNF](https://github.com/toml-lang/toml/blob/1.0.0/toml.abnf)); the space that TOML allows does not carry over to a source timestamp.
- Provsnap enforces these rules with its own checks and with no new dependency.
- A recipe that breaks one of them is rejected as invalid input, with exit code 2 ([ADR 0013](0013-exit-codes-and-error-model.md)).

### Consequences

- Good: a recipe has the same outcome under every supported interpreter: the same lock, or the same error.
- Good: a recipe cannot use TOML 1.1.0 syntax, even on Python 3.15, and every valid recipe stays readable by tools that know only TOML 1.0.
- Good: the limits refer only to the text, so an implementation in another language can apply them without knowing CPython's settings.
- Bad: provsnap carries its own checks on TOML text beside `tomllib`, in place of a parser dependency.
  That code must track the TOML 1.0.0 grammar exactly where it matters (strings, comments, keys, and the four additions), and a defect in it would reject a valid recipe or accept an invalid one.
- Bad: people used to `pixi.toml`, which accepts TOML 1.1 ([pixi manifest](https://pixi.sh/latest/reference/pixi_manifest/)), may write a multiline inline table that a recipe rejects.
- Neutral: some other points on which TOML libraries can differ are not settled by this record.
  They include line endings inside multiline strings, and whether the parts of a table header are added to those of the keys under it.
  TOML 1.0.0 itself says that "TOML parsers should feel free to normalize newline to whatever makes sense for their platform" ([TOML v1.0.0](https://toml.io/en/v1.0.0)).
- Neutral: the file format of a license registry is not yet specified, and of these rules only the key-part cap is decided for it so far.
- Risk: a later CPython could change `tomllib` again, for example by adding its own nesting cap, as Tomli did with 400 ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)).
  Such a change, with a cap no lower than ours, would not alter an outcome, because provsnap's caps would then be the lower ones and are checked first, and the cross-interpreter tests below would show it if it did.

### Confirmation

- `src/provsnap/_core/toml_text.py` holds the checks on TOML text that run before `tomllib`.
- `tests/unit/core/test_toml_text.py` checks each rule:
    - Each addition of TOML 1.1 is refused.
    - An integer beyond 64 bits is refused.
    - A float that rounds to an infinity is refused, while `inf` and `nan` are read.
    - Values nest at most 32 deep, and a thousand nested arrays are refused before `tomllib` could recurse.
    - A key has at most 32 parts.
- `tests/property/test_oracle_toml.py` checks on generated texts that the product and the independent verifier of [ADR 0016](0016-normative-specification-and-blind-verifier.md) agree on what they accept and on the limits.
- The specification's `toml-*` known-answer vectors fix the outcome of each rule as data ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- The test suite runs on every supported interpreter, from Python 3.12 to 3.15, in the local gate.
  The `check` task of `pixi.toml` depends on `test-all`, which runs the tests in `py312`, `py313`, `py314`, `py315`, and `py312-min` ([ADR 0046](0046-local-gates-as-the-source-of-truth.md), [ADR 0041](0041-pixi-environments-and-dependency-floors.md)), and that chain is what shows that a recipe has one outcome on all of them.

## Pros and Cons of the Options

### TOML 1.0.0 on Every Interpreter, with Four Limits Decided by the Text

Provsnap scans the text before `tomllib` reads it, rejects the four TOML 1.1.0 additions, and applies the four limits.

- Good, because the outcome depends only on the text, on every interpreter and under every setting.
- Good, because no dependency is added.
- Good, because every valid recipe is also valid TOML 1.0.0, readable by any conforming parser.
- Bad, because provsnap owns its own checks on TOML text, which need careful tests.

### Allowing TOML 1.1.0

Accept the TOML 1.1.0 forms on every interpreter.

- Good, because recipe authors could use multiline inline tables, as pixi allows.
- Bad, because every implementation on Python 3.12 to 3.14 would then need a parser of its own, and a recipe that used the new syntax could not be read by tools that know only TOML 1.0.

### Accepting Whatever the Installed TOML Library Accepts

Leave the version and the limits to `tomllib`.

- Good, because it needs no code.
- Bad, because the outcome would then depend on the interpreter's version and settings: the same recipe could lock on 3.15 and fail on 3.12.
  A long integer or a deep array would also succeed or fail by the interpreter's digit limit and recursion limit.

### Reading a Float That Overflows As `inf`

Accept `1e400` as an infinity, as `tomllib` does.

- Good, because it matches the current behavior of the standard library.
- Bad, because a value the author wrote as a finite number would become a different value, which is the silent change [ADR 0014](0014-toml-recipes.md) rules out.
  We chose to reject it.

### A Cap on the Depth of the Whole Parsed Document

Count every level of the parsed document, dotted keys and table headers included, against one cap.

- Good, because one number would cap the depth of the whole document.
- Bad, because dotted keys and table headers nest no value, so a cap on them is a different limit from a cap on nested values, and the library limits key parts and recursion separately.
  We chose a cap on nested values and a separate cap on key parts.

### A Third-Party TOML 1.0.0 Parser

Depend on a parser that reads only TOML 1.0.0, such as a pinned release of Tomli before 2.4.0, which added TOML 1.1.0 ([Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md)).

- Good, because the version question would be settled by the dependency.
- Bad, because it adds a runtime dependency, and a pinned old release receives fixes only by backport.
- Bad, because it would not settle the limits: integers, overflowing floats, and recursion would still be the parser's choices.
  We chose to enforce the rules with no new dependency.

## Open Questions and Further Research

- When, if ever, should recipes admit TOML 1.1.0?
  Every supported interpreter would read the new forms once the supported floor reaches an interpreter whose `tomllib` reads 1.1.0, and tools that know only TOML 1.0 still would not.
  That question needs a survey of which TOML readers in other languages support 1.1.0, and a decision on whether recipe syntax may grow within one lock version.
  (research priority: medium)
- Do TOML parsers in the languages a third-party verifier is likely to use (Go, Rust, JavaScript, Java) agree with our limits, and what do they do at 64-bit overflow, at `1e400`, and at deep nesting?
  A survey that runs the `toml-*` vectors through the common parsers of each language would show how much code a verifier in that language must add, and whether 32 is a safe cap everywhere.
  (research priority: high)
- Should the gate also run the TOML 1.0.0 file list of toml-test against provsnap's checks ([toml-test](https://github.com/toml-lang/toml-test))?
  It would test our checks against the shared suite, at the cost of a test-only dependency on the suite's files.
  (research priority: medium)
- How should line endings inside multiline strings be read, and should the parts of a table header be added to those of the keys under it?
  The specification draft proposes answers that are not yet approved, so both stay open here; we would settle them in the approval of the specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
  (research priority: medium)
- What is the file format of a license registry, and which of these rules beyond the key-part cap apply to it?
  That question waits for the license-engine work ([ADR 0030](0030-license-engine.md)).
  (research priority: low)

## Related Decisions

- [ADR 0014](0014-toml-recipes.md): recipes are TOML, read with `tomllib`.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): the supported interpreters, Python 3.12 to 3.15.
- [ADR 0013](0013-exit-codes-and-error-model.md): exit code 2 for invalid input.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification and vectors that state these rules as data.
- [ADR 0018](0018-canonical-json-and-number-domain.md): the number domain of the lock, which differs from that of a recipe.
- [ADR 0030](0030-license-engine.md): the license registry, which shares the key-part cap.
- [ADR 0025](0025-date-window-semantics.md): date semantics, where the letter-case rule for source timestamps applies.

## References

1. [TOML v1.0.0](https://toml.io/en/v1.0.0).
   Tom Preston-Werner, Pradyun Gedam, et al., version 1.0.0, 2021-01-11.
   Accessed 2026-11-28.
2. [TOML v1.0.0 ABNF grammar](https://github.com/toml-lang/toml/blob/1.0.0/toml.abnf).
   toml-lang, tag 1.0.0.
   Accessed 2026-11-28.
3. [TOML Changelog](https://github.com/toml-lang/toml/blob/main/CHANGELOG.md).
   toml-lang, entry 1.1.0 of 2025-12-18.
   Accessed 2026-11-28.
4. [tomllib: Parse TOML files (Python 3.12)](https://docs.python.org/3.12/library/tomllib.html).
   Python Software Foundation.
   Accessed 2026-11-28.
5. [tomllib: Parse TOML files (Python 3.15)](https://docs.python.org/3.15/library/tomllib.html).
   Python Software Foundation.
   Accessed 2026-11-28.
6. [What's New In Python 3.15](https://docs.python.org/3.15/whatsnew/3.15.html).
   Python Software Foundation.
   Accessed 2026-11-28.
7. [PEP 790: Python 3.15 Release Schedule](https://peps.python.org/pep-0790/).
   Hugo van Kemenade.
   Accessed 2026-11-28.
8. [PEP 680: tomllib: Support for Parsing TOML in the Standard Library](https://peps.python.org/pep-0680/).
   Taneli Hukkinen and Shantanu Jain, Final.
   Accessed 2026-11-28.
9. [Lib/tomllib/_parser.py](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_parser.py).
   CPython, 3.12 branch.
   Accessed 2026-11-28.
10. [Lib/tomllib/_re.py](https://github.com/python/cpython/blob/3.12/Lib/tomllib/_re.py).
    CPython, 3.12 branch.
    Accessed 2026-11-28.
11. [Integer string conversion length limitation](https://docs.python.org/3.12/library/stdtypes.html#int-max-str-digits).
    Python 3.12 documentation, Python Software Foundation.
    Accessed 2026-11-28.
12. [sys.setrecursionlimit](https://docs.python.org/3/library/sys.html#sys.setrecursionlimit).
    Python documentation, Python Software Foundation.
    Accessed 2026-11-28.
13. [toml-test](https://github.com/toml-lang/toml-test).
    toml-lang, README at main.
    Accessed 2026-11-28.
14. [tests/valid/integer/long.toml](https://github.com/toml-lang/toml-test/blob/main/tests/valid/integer/long.toml).
    toml-test, main branch.
    Accessed 2026-11-28.
15. [tests/invalid/integer](https://github.com/toml-lang/toml-test/tree/main/tests/invalid/integer).
    toml-test, main branch, directory listing.
    Accessed 2026-11-28.
16. [Tomli changelog](https://github.com/hukkin/tomli/blob/master/CHANGELOG.md).
    Taneli Hukkinen, releases 2.3.1 to 2.5.0.
    Accessed 2026-11-28.
17. [Pixi Manifest](https://pixi.sh/latest/reference/pixi_manifest/).
    prefix.dev.
    Accessed 2026-11-28.
18. [RFC 3339: Date and Time on the Internet: Timestamps](https://www.rfc-editor.org/rfc/rfc3339).
    G.
    Klyne, C.
    Newman, IETF, July 2002.
    Accessed 2026-11-28.
19. [RFC 8259: The JavaScript Object Notation (JSON) Data Interchange Format](https://www.rfc-editor.org/rfc/rfc8259).
    T.
    Bray, Ed., IETF, December 2017.
    Accessed 2026-11-28.
