# ADR 0018: Canonical JSON and the Number Domain

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Canonical JSON in provsnap is RFC 8785, produced by the `rfc8785` library through one wrapper in `_core/canonical.py` that turns every library error into a typed provsnap error.
A value maps to JSON by its column's declared type, never by the value itself.
Integers are JSON numbers within ±(2^53 − 1), a `float64` is written as RFC 8785 writes it, strings keep their exact code points, a `date32` is `YYYY-MM-DD`, and every other Arrow type is refused.
Each source is parsed into the declared type, and a number that provsnap computes never enters a hash.
The lock's own integers are bounded to 0 through 2^53 − 1.
Two needs drove the decision: every digest is SHA-256 over canonical JSON, so one value must always give one byte string, and the same record must hash alike whichever fetch path produced it.

## Context and Problem Statement

Every digest in a lock is SHA-256 over canonical JSON, so one value must always give one byte string.
RFC 8785, the JSON Canonicalization Scheme, defines such a form.
The scheme sorts object keys by UTF-16 code units, writes no whitespace, and writes every number as an IEEE 754 binary64 value, as ECMAScript does ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
RFC 8785 is an Informational document published as an Independent Submission, "not an Internet Standards Track specification" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).

RFC 8785 requires that "JSON number data MUST be expressible as IEEE 754 double-precision values", recommends JSON strings for "longer integers than offered by IEEE 754 double precision", and requires an error for NaN and Infinity ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
It builds on I-JSON, under which "An I-JSON sender cannot expect a receiver to treat an integer whose absolute value is greater than 9007199254740991 (i.e., that is outside the range [-(2**53)+1, (2**53)-1]) as an exact value" ([RFC 7493](https://www.rfc-editor.org/rfc/rfc7493)).
That bound is JavaScript's `Number.MAX_SAFE_INTEGER`, 2^53 − 1 ([MDN Web Docs](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER)).

Our own prototypes and live probes on 2026-11-27 then checked the `rfc8785` library and the data of the 0.1 sources:

- `rfc8785` matched all 24 number samples in Appendix B of RFC 8785, identically on Python 3.12 and 3.15.
  It refused integers outside ±(2^53 − 1), NaN, infinities, `bytes`, `date`, `Decimal`, sets, and non-string keys.
  A lone surrogate in a key raised a bare `UnicodeEncodeError`, not the library's own error.
  The library's source sets its integer bounds to `2**53 - 1` and `-(2**53) + 1` and defines `IntegerDomainError` and `FloatDomainError` ([the library's repository](https://github.com/trailofbits/rfc8785.py)).
- `rfc8785` writes the integer `1` and the float `1.0` both as `1`, and `10000.0` as `10000`.
- PubChem returns `XLogP` and `TPSA` as JSON numbers, and `MolecularWeight` and `ExactMass` as JSON strings with trailing zeros, such as `"314.06128010"`.
- ChEMBL stores `STANDARD_VALUE` as a number beside a separate `STANDARD_RELATION`.
  SQLite returns such a column as `int` for some rows and `float` for others, with no source text left.
  SQLite's documentation explains why: a column with NUMERIC affinity converts text to "INTEGER or REAL (in order of preference)", so "the string '3.0e+5' is stored in a column with NUMERIC affinity as the integer 300000" ([SQLite, data types](https://www.sqlite.org/datatype3.html)).
- Values read from Arrow tables with `pyarrow` include `date`, `Decimal`, `bytes`, and non-finite floats, and nanosecond timestamps raise an error.

No 0.1 source needs an integer beyond 2^53 − 1: PubChem CID 150,000,000 exists and CID 2,147,483,000 does not, and ChEMBL 37 holds 24,527,044 activities.
No count or byte size in a lock can reach 2^53, which as a byte count is about 9 petabytes.

## Decision Drivers

- One value always gives one byte string, on every platform and in every language.
- The same record hashes alike whichever fetch path produced it, so bulk and API locks of the same PubChem compounds give identical roots.
- A column hashes all its rows in one form, never numbers for some rows and strings for others.
- An out-of-range or unsupported value is an error, never a silent change.
- The rules are short enough that a third party can implement them from the specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- No canonicalizer of our own when a maintained one exists, and a fallback if it stops being maintained.

## Prior Art and Market

Several canonical forms exist for JSON and for its binary relatives, and they differ mainly in how they treat numbers.

| Scheme | Key order | Numbers | Status |
| --- | --- | --- | --- |
| RFC 8785 (JCS) | UTF-16 code units | Every number is binary64, written as ECMAScript writes it; NaN and Infinity are errors; integers are recommended to be within ±9007199254740991 ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)) | Informational, Independent Submission |
| Matrix canonical JSON | Sorted in lexicographic order by Unicode code point | "Numbers in the JSON must be integers in the range [-(2**53)+1, (2**53)-1]", with no exponent, no decimal places, and no negative zero ([Matrix specification](https://spec.matrix.org/v1.16/appendices/#canonical-json)) | Part of the Matrix specification |
| OLPC (One Laptop per Child) canonical JSON, used by TUF (The Update Framework) | Sorted in lexicographic order | "Floating point numbers are not allowed" ([OLPC wiki, archived](https://web.archive.org/web/20241203060657/https://wiki.laptop.org/go/Canonical_JSON)); TUF's examples omit floating-point numbers ([TUF specification](https://theupdateframework.github.io/specification/latest/)) | A wiki page; used by TUF |
| Deterministic CBOR (RFC 8949, section 4.2) | Lexicographic order of "their deterministic encodings", compared byte by byte | Shortest form for integers and floats; a protocol that treats integers and floats as interchangeable "needs to specify" how `1.0` is encoded ([RFC 8949](https://www.rfc-editor.org/rfc/rfc8949)) | Internet Standard (STD 94) |
| Protocol Buffers JSON mapping | Not a canonical form | `int64`, `fixed64`, and `uint64` are written as decimal strings, so that "no precision loss will occur" on large `int64` values "by any implementation" ([ProtoJSON](https://protobuf.dev/programming-guides/json/)) | Google documentation |
| Python `json.dumps` | Sorted on request | Writes `NaN`, `Infinity`, and `-Infinity` by default, unless `allow_nan` is false ([Python, the JSON module](https://docs.python.org/3/library/json.html)) | Not a canonical form |

First, Matrix and OLPC avoid the writing of floats, the part of canonical JSON whose algorithm RFC 8785 leaves out of its text "Due to the relative complexity of this part" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)), by forbidding floats.
Provsnap cannot: PubChem sends some properties as JSON numbers, and ChEMBL's values reach us as SQLite numbers whose source text is gone.
RFC 8785 is the JSON scheme among these that defines a deterministic text for every finite binary64 value, and that property is why we use it.
Second, deterministic CBOR states the problem that our type-directed mapping answers: when integers and floats are interchangeable, a protocol must say which form a value takes ([RFC 8949](https://www.rfc-editor.org/rfc/rfc8949)).
RFC 8785 answers it for us by writing `1` and `1.0` alike.
Third, the Protocol Buffers mapping and I-JSON both write large integers as strings ([ProtoJSON](https://protobuf.dev/programming-guides/json/); [RFC 7493](https://www.rfc-editor.org/rfc/rfc7493)).
Protocol Buffers decides by declared width, and I-JSON leaves the choice to the application; provsnap decides by declared column type, so that a column is always one or the other.

Of the implementations of the scheme, the Python one we use, `rfc8785`, is "A pure-Python, no-dependency implementation of RFC 8785", licensed Apache-2.0 ([its repository](https://github.com/trailofbits/rfc8785.py)).
Its latest release on PyPI is 0.1.4, uploaded on 2024-09-27, with the classifier "Development Status :: 4 - Beta" ([PyPI](https://pypi.org/project/rfc8785/)), and its repository was last pushed on 2026-11-11 ([its repository](https://github.com/trailofbits/rfc8785.py)).
RFC 8785 lists other open-source implementations, in JavaScript, Java, Go, .NET, and Python, that "have been verified to be compatible with JCS" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)), which is what a verifier in another language would start from.

For a third-party verifier, this decision is meant to make a snapshot ID portable.
A verifier written in JavaScript, Go, or Java can start from one of the RFC 8785 implementations that RFC 8785 lists ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)) and use the column types in the schema to reach the same bytes.
The first open question below has yet to confirm that path.

## Considered Options

1. RFC 8785 through `rfc8785`, with a mapping by declared column type and one integer rule (chosen).
2. Encoding by value, with integers outside the range, and large counts, written as strings.
3. The Protocol Buffers JSON mapping, with 64-bit integers always as decimal strings and narrower ones as numbers.
4. Floats only as source text.
5. Each value hashed in whatever form its source provides.
6. Another canonical form: an integer-only canonical JSON, such as Matrix's or OLPC's, or deterministic CBOR.

## Decision Outcome

Chosen option: RFC 8785 through `rfc8785`, with a mapping by declared column type and one integer rule.
It has the smallest specification of the mappings we compared that can hold the floats the 0.1 sources send, and it fails closed because the library refuses what is out of range.
It is also designed to keep bulk and API locks of the same PubChem compounds on identical roots, because the schema fixes every column's type; hashing each value in its source's form would not.

### Rules

- Canonical JSON is RFC 8785, produced by the `rfc8785` library through one wrapper in `_core/canonical.py`.
  The wrapper maps every exception the library raises, `UnicodeEncodeError` included, to a typed provsnap error.
- A value maps to JSON by its column's declared type, never by the value itself:
    - Null is `null`, and a boolean is `true` or `false`.
    - A signed or unsigned integer of any width is a JSON number within ±(2^53 − 1).
      A column whose integers can exceed that range is declared a string column by its adapter.
    - A `float64` is a JSON number as RFC 8785 writes it.
      NaN and infinities are rejected, −0.0 serializes as `0`, and `float32` is not allowed.
    - A string, whether Arrow `string`, `large_string`, `string_view`, or a dictionary of strings, is a JSON string with the same code points.
    - A `date32` is the string `YYYY-MM-DD`.
    - A list of an allowed scalar is a JSON array in its stored order, and an adapter sorts a list that is a set by meaning.
    - Every other Arrow type is not allowed, including struct, map, binary, decimal, timestamp, time, duration, and union.
      A nested provider payload is stored as one string column that holds its RFC 8785 text.
- The record-set schema fixes each column's type, and every source is parsed into that type:
    - A string column holds the text exactly as received, with no reformatting, so `"314.4"` keeps its trailing zero and `>10000` stays verbatim.
    - A numeric column is hashed by value, so the text `1.2` in a bulk file and the JSON number `1.2` hash alike.
- A number that provsnap computes, such as the parsed form of a source-text value, never enters a hash ([ADR 0020](0020-record-hash-coverage.md)).
- The lock's own integer fields are bounded to 0 through 2^53 − 1 ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).
- PubChem `Complexity` is recorded and hashed as its exact value, as a `float64`.
  On the API path it is read from a response that carries the exact value, such as the CSV (comma-separated values) output of PUG-REST, PubChem's REST interface.
  On the bulk path it is read from the SDF (structure-data file) downloads.

A `date32` counts days from 1970-01-01, as Arrow's `date32()` type is defined: "32-bit date (days since UNIX epoch 1970-01-01)" ([Apache Arrow data types](https://arrow.apache.org/docs/python/api/datatypes.html)).

### Consequences

- Good: an out-of-range value is an error, never a silent change: the library refuses it, and the wrapper turns the refusal into a typed error.
- Good: bulk and API locks of the same PubChem compounds can give identical `compounds` roots, because each column has one type and each source is parsed into it; the cross-path contract test planned with the PubChem adapter will enforce it.
- Neutral: the JSON output of PubChem truncates `Complexity` to an integer for about 15.5% of records.
  That truncation is why the last rule reads the column, a `float64`, from a source that carries the exact value.
- Good: tests check the library against the RFC 8785 vectors and give one known-answer vector to each row of the mapping.
  A Hypothesis test compares the wrapper's output with a second serializer on values that hold no floats.
- Neutral: throughput was measured at 81,000 records a second for 14 columns, so 24.5 million ChEMBL activities take about five minutes on one core.
- Neutral: vendoring the library's single module is the fallback if it stops being maintained, and is not needed until then.
  Vendoring would copy in outside code, which needs a new record ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).
- Neutral: recipe numbers follow TOML instead: an integer must fit 64 bits, and a float written with digits that rounds to infinity is rejected ([ADR 0015](0015-toml-1-0-with-fixed-limits.md)).
- Bad: a mass that PubChem sends as a string is hashed as that string, so a reader who wants a number must parse it, and the parsed number stays out of every hash.
- Risk: the library is a Beta release, and RFC 8785 is not on the standards track.
  We would notice a regression through the RFC 8785 vectors and the differential test, and a lapse in maintenance through the dependency review ([ADR 0056](0056-dependency-updates.md)).
- Risk: a verifier in another language may write some binary64 value differently from RFC 8785 if its library is not compliant.
  The 24 Appendix B samples and the specification's number vectors are the check, and a verifier that fails them fails visibly.

### Confirmation

- `src/provsnap/_core/canonical.py` is the only module that calls `rfc8785`.
- `tests/unit/core/test_canonical.py` checks the integer and float domains, key sorting with no whitespace, that an integer and an equal float give the same bytes, and that a refusal by the library becomes a typed error.
- `tests/unit/core/test_lock_v1_vectors.py` runs the specification's vectors through provsnap, including the `num-rfc8785-b*` vectors that carry the 24 finite samples of RFC 8785 Appendix B.
- `tests/property/test_core_canonical.py` checks on generated values that member order never changes the bytes, that an integer and the equal float give one form, and that a value outside the mapping is a type mismatch.
- The specification's number, string, and value vectors fix each row of the mapping as data, and the independent verifier reproduces them with its own serializer ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- The cross-path contract test for PubChem `compounds` roots is planned with the PubChem adapter; until then nothing checks that bulk and API roots agree.

## Pros and Cons of the Options

### RFC 8785 Through `rfc8785`, with a Mapping by Declared Column Type

RFC 8785 writes every hashed value; its column's type fixes its JSON form; integers must fit ±(2^53 − 1) or the column is a string column.

- Good, because one column always hashes in one form.
- Good, because the library refuses out-of-range integers and non-finite floats, so the scheme fails closed.
- Good, because a verifier in another language can start from an existing RFC 8785 library, such as those that RFC 8785 lists ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
- Bad, because it depends on a small library that is still marked Beta ([PyPI](https://pypi.org/project/rfc8785/)).
- Bad, because an adapter must declare every column's type correctly, including choosing string for integers that can grow past 2^53 − 1.

### Encoding by Value

Write integers outside the range, and large counts, as strings, and every other integer as a number.

- Good, because no value would ever be refused.
- Bad, because one column would then hash some rows as numbers and others as strings, and no count in a lock can reach the bound.

### The Protocol Buffers JSON Mapping

Write 64-bit integers always as decimal strings and narrower ones as numbers ([ProtoJSON](https://protobuf.dev/programming-guides/json/)).

- Good, because it is established: it is the JSON mapping that the Protocol Buffers documentation defines ([ProtoJSON](https://protobuf.dev/programming-guides/json/)).
- Bad, because a record's hash would then depend on the declared width of its integers, so a schema change from 32-bit to 64-bit integers would change every hash without changing a value.

### Floats Only as Source Text

Hash every non-integer number as the text the source sent.

- Good, because the hash would never depend on float formatting.
- Bad, because it cannot be applied to the 0.1 sources: PubChem sends some values as JSON numbers, and SQLite has already discarded the source text of ChEMBL values ([SQLite, data types](https://www.sqlite.org/datatype3.html)).

### Each Value Hashed in Whatever Form Its Source Provides

Hash a number as a number when the source sends one, and as text when the source sends text.

- Good, because nothing is converted.
- Bad, because bulk and API locks of the same PubChem compounds must give identical roots, and the bulk text `1.2` and the API's number `1.2` would then hash differently.

### Another Canonical Form

Use an integer-only canonical JSON such as Matrix's or OLPC's, or deterministic CBOR.

- Good, because the integer-only forms avoid float formatting altogether ([Matrix specification](https://spec.matrix.org/v1.16/appendices/#canonical-json); [OLPC wiki, archived](https://web.archive.org/web/20241203060657/https://wiki.laptop.org/go/Canonical_JSON)), and CBOR is an Internet Standard with a stated deterministic encoding ([RFC 8949](https://www.rfc-editor.org/rfc/rfc8949)).
- Bad, because the integer-only forms cannot hold the float values that PubChem and ChEMBL supply.
- Bad, because deterministic CBOR is binary, so its canonical bytes cannot be read by eye and must be checked through hexadecimal, as the hand check of the known-answer vectors already does for non-printable bytes ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- Bad, because the lock itself is JSON.

## Open Questions and Further Research

- Do the RFC 8785 libraries in the languages a third-party verifier would use (the JavaScript, Java, Go, and .NET implementations that RFC 8785 lists, and others) agree with `rfc8785` on every number vector in the specification?
  A survey that runs our vectors through each would show whether "use any RFC 8785 library" is safe advice, or whether some need a fix.
  (research priority: high)
- Do the bulk SDF path and the PUG-REST path give the same binary64 value for every float column of every compound, `Complexity` included?
  The cross-path contract test will check samples; a full comparison over one bulk release would need a heavy download, which needs our explicit approval.
  (research priority: medium)
- Is the 15.5% truncation of `Complexity` in PubChem's JSON output stable across compounds and over time, and does PubChem document it?
  An answer from PubChem would let the record cite a public source in place of our measurement.
  (research priority: low)
- What is our trigger for vendoring `rfc8785`: a period without releases, an unfixed defect, or a change of maintainer?
  Writing the trigger down now would make the fallback a decision rather than a judgment under pressure ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).
  (research priority: low)
- Will a later source need integers above 2^53 − 1, for example 64-bit identifiers, and is a string column always the right answer for them?
  (research priority: low)

## Related Decisions

- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification and vectors that restate these rules byte by byte.
- [ADR 0017](0017-lock-in-three-parts.md): the two IDs that are SHA-256 over canonical JSON.
- [ADR 0020](0020-record-hash-coverage.md): which columns a record's hash covers, and the columns that hold computed numbers.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): JSON-native lock fields with bounded integers.
- [ADR 0015](0015-toml-1-0-with-fixed-limits.md): the different number rules of a recipe.
- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): why vendoring the library would need its own record.
- [ADR 0019](0019-unicode-without-normalization.md): strings keep their exact code points.

## References

1. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785).
   A.
   Rundgren, B.
   Jordan, S.
   Erdtman, Independent Submission, Informational, June 2020.
   Accessed 2026-11-28.
2. [RFC 7493: The I-JSON Message Format](https://www.rfc-editor.org/rfc/rfc7493).
   T.
   Bray, Ed., IETF, March 2015.
   Accessed 2026-11-28.
3. [Number.MAX_SAFE_INTEGER](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER).
   MDN Web Docs, Mozilla.
   Accessed 2026-11-28.
4. [Matrix Specification v1.16, Appendices: Canonical JSON](https://spec.matrix.org/v1.16/appendices/#canonical-json).
   The Matrix.org Foundation.
   Accessed 2026-11-28.
5. [Canonical JSON (OLPC wiki, archived 2024-12-03)](https://web.archive.org/web/20241203060657/https://wiki.laptop.org/go/Canonical_JSON).
   One Laptop per Child.
   Accessed 2026-11-28.
6. [The Update Framework Specification](https://theupdateframework.github.io/specification/latest/).
   The Update Framework project.
   Accessed 2026-11-28.
7. [RFC 8949: Concise Binary Object Representation (CBOR)](https://www.rfc-editor.org/rfc/rfc8949).
   C.
   Bormann, P.
   Hoffman, IETF, December 2020.
   Accessed 2026-11-28.
8. [ProtoJSON Format](https://protobuf.dev/programming-guides/json/).
   Google, Protocol Buffers documentation.
   Accessed 2026-11-28.
9. [json: JSON encoder and decoder](https://docs.python.org/3/library/json.html).
   Python Software Foundation.
   Accessed 2026-11-28.
10. [rfc8785.py](https://github.com/trailofbits/rfc8785.py).
    Trail of Bits.
    Accessed 2026-11-28.
11. [rfc8785 on PyPI](https://pypi.org/project/rfc8785/).
    Python Package Index, release 0.1.4 of 2024-09-27.
    Accessed 2026-11-28.
12. [Datatypes In SQLite](https://www.sqlite.org/datatype3.html).
    SQLite project.
    Accessed 2026-11-28.
13. [Data Types and Schemas](https://arrow.apache.org/docs/python/api/datatypes.html).
    Apache Arrow Python API reference, The Apache Software Foundation.
    Accessed 2026-11-28.
