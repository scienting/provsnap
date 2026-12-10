# Provsnap Lock Version 1: Normative Specification

- **Status:** Final (Approved).
- **Date:** 2026-12-08.
- **Companion file:** `lock-v1-vectors.json`, the known-answer vectors.
- **Sources:** this document was written from the design records of the provsnap project.
  Where the text says "the design", "the plan", or "a design decision", it means those records.
  They are not part of this document.

A `snapshot.lock` pins every file and record of a dataset by SHA-256.
This document defines every digest in a lock, byte for byte, so that a third party can recompute each one without provsnap's code.

## 1. Scope, Conformance, and Terms

### 1.1 Scope

This document defines lock version 1:

- The encodings every digest rests on (section 2);
- The mapping from typed column values to canonical JSON (section 3);
- The record hash (section 4), the schema hash (section 5), the two Merkle roots and the record-set digest (section 6), the sequence digest (section 7), and the two artifact digests (section 8);
- The lock document, field by field (section 9), and its two IDs (section 10);
- How a recipe's selection is normalized before it enters a lock (section 11);
- Date semantics (section 12);
- How a lock is read, and how lock versions change (section 13);
- What a snapshot ID depends on, and what it must not depend on (section 14).

It does not define:

- How an adapter fetches data, which columns its record sets have, or the `_id` template of each record set.
  An adapter decision record fixes those before the adapter is built;
- The store layout, the Parquet encoding of tables, the retrieval manifest, or the bundle format;
- The license registry's file format, and which license each of its rules assigns.
  How a rule is matched against a record is defined here (section 9.9), because it decides `_license`;
- Command behavior, and exit codes other than those for a rejected input (sections 1.6 and 13).

### 1.2 Conformance

The keywords MUST, MUST NOT, REQUIRED, SHALL, SHALL NOT, SHOULD, SHOULD NOT, RECOMMENDED, MAY, and OPTIONAL are to be read as in RFC 2119 and RFC 8174, and only when they appear in capitals.

Three roles conform to this document.

- A **writer** produces a lock document and every digest in it.
- A **reader** parses a lock document and accepts or rejects it (section 13).
- A **verifier** recomputes digests from a lock and the data it names.
  Its inputs are the lockfile; for each record set, the schema description and the records in the carrier of section 3.5; and the bytes of each artifact.
  It needs no network and no provsnap code.

An implementation conforms when it follows every rule that applies to its role.
It MUST also reproduce `lock-v1-vectors.json`: for each accepted vector, exactly the canonical bytes and the digest; for each rejected vector, a rejection with the listed error condition (section 1.5).

Sections and paragraphs marked "(informative)" are not normative.
Examples are informative.
If an example and a rule disagree, the rule wins, and the disagreement is a defect in this document.

### 1.3 Terms

| Term | Meaning |
| --- | --- |
| Record set | A named table of records with one schema, such as `rcsb.entries`. |
| Record | One row of a record set. It has a value, possibly null, for every column. |
| Column | A named, typed field of a record set. |
| Hashed column | A column whose values enter the record hash (section 4). |
| Schema description | The JSON value that describes a record set's columns (section 5). |
| Index | The table of `_id`, `_record_sha256`, `_public_on`, `_public_precision`, and `_license` for a record set (section 6.1). |
| Data root | The Merkle root over a record set's record hashes (section 6.3). |
| License root | The Merkle root over a record set's license assignments (section 6.4). |
| Artifact | A file or response body that a run fetched. |
| Pinned artifact | An artifact whose exact bytes upstream addresses durably, such as a release file (section 8.4). |
| Observed artifact | Any other artifact, such as an API response (section 8.4). |
| Pin | What fixes the state of a source: a release, an as-of date, or nothing (section 9.3). |
| Selection | Which records of a source a recipe asks for, in normalized form (section 9.4). |
| Selection unit | One upstream entity that a selection names in `ids`, discovers by a window, or receives as one row of a query. |
| Tier | What upstream alone lets a later rebuild prove, for one record set (section 9.7). |
| Transform | The named, versioned step that produced a record set (section 9.8). |
| Derived lock | A lock computed from another lock, its parent (section 9.8). |
| Canonical JSON | The RFC 8785 serialization of a JSON value, as profiled in section 2.3. |
| Digest string | The text form of an SHA-256 digest (section 2.1). |

### 1.4 Notation

- `SHA-256(b)` is the 32-byte SHA-256 digest (FIPS 180-4) of the byte string `b`.
- `hex(b)` writes bytes as lowercase hexadecimal digits, two per byte.
- `digest(b)` is the digest string of `b`: the text `sha256:` followed by `hex(SHA-256(b))`.
- `JCS(v)` is the canonical JSON of the JSON value `v`, as UTF-8 bytes (section 2.3).
- `a || b` is the concatenation of two byte strings.
  `0x00` and `0x01` are single bytes.
- **Byte order** means: compare two byte strings byte by byte as unsigned values; at the first difference the smaller byte sorts first; a string that is a proper prefix of another sorts first.
  For ASCII strings this is plain ASCII order.
  It is not numeric order: `"10"` sorts before `"2"`.
- `2^53 - 1` is 9007199254740991.
- A **pattern** is a regular expression over ASCII characters, written between `^` and `$`.
  A string matches only when the whole string matches: `^` is the very start and `$` is the very end, and `$` does not match before a final linefeed.
  A class such as `[0-9]` holds exactly the ASCII characters it lists.

### 1.5 Error Conditions

Every input that this document rejects is rejected with one of the conditions below.
The codes are stable identifiers.
Vectors name them in their `error` member.

| Code | Raised when |
| --- | --- |
| `canonical.integer_out_of_domain` | An integer is outside -(2^53 - 1) to 2^53 - 1 (sections 2.3.2, 3.2). |
| `canonical.float_not_finite` | A `float64` value is NaN or an infinity, or decimal text rounds to an infinity (sections 2.3.2, 3.3). |
| `canonical.invalid_unicode` | A string or an object key holds a code point that is not a Unicode scalar value, or bytes that should be text are not well-formed UTF-8 (section 2.2). |
| `canonical.type_mismatch` | A value does not fit the type its column declares, a source value cannot be converted to it under section 3.3, or text that should be JSON is not. It is also raised when a carrier file is not framed as section 3.5 requires, or when a value of a record's license key is neither a string nor null (section 9.9). |
| `canonical.null_not_allowed` | A null sits in a non-nullable column, or a list has a null element (section 3.2). |
| `canonical.date_out_of_range` | A `date32` value, or the UTC date of a source timestamp, is outside 0001-01-01 to 9999-12-31 (sections 2.4 and 12.1). |
| `canonical.duplicate_key` | An object in a nested payload has one key twice (section 3.4). |
| `canonical.nesting_too_deep` | JSON text other than a lockfile nests deeper than 32 levels (section 2.6). |
| `schema.missing` | A record set has no schema description (section 5.1). |
| `schema.invalid_name` | A column name breaks the grammar or uses a reserved name (section 4.1). |
| `schema.duplicate_name` | Two columns share a name (section 4.1). |
| `schema.invalid_field` | A field has an unknown type or role, the wrong set of attributes, or an invalid attribute value (section 5.2). |
| `schema.role_rule` | A schema breaks a role rule (section 5.4). |
| `record.invalid_id` | An `_id` breaks the grammar of section 4.2. |
| `record.duplicate_id` | Two records of one record set share an `_id` (section 6.1). |
| `record.column_mismatch` | A record lacks a described column or has a column the schema does not describe (section 4.3), or a line of the record carrier is JSON but not an object (section 3.5). It is also raised when a record's license key is not an object or does not hold exactly the key columns (section 9.9). |
| `record.invalid_value` | A value breaks a rule tied to its column's role (section 5.4), an index value is malformed (section 6.1), or a record of a query record set disagrees with its own columns or fails the source filter of its query (section 9.12). |
| `index.unsorted` | A stored index is not in ascending `_id` byte order (section 6.1). |
| `index.lock_mismatch` | An index disagrees with the lock it is presented with: its record count, its data root, or its license root is not the lock's (section 6.1). |
| `date.invalid` | A date string is malformed or impossible, a date-time stands where a date is expected, a record's date and precision disagree, or a source timestamp carries no time zone or states a date outside the calendar (sections 2.4, 11.4, 12.1, 12.2). |
| `date.invalid_window` | A window has no bound, or `since` is not earlier than `before` (section 12.3). |
| `sequence.invalid_character` | A sequence holds a byte that is neither an ASCII letter nor ASCII whitespace (section 7.1). |
| `sequence.empty` | A sequence has no letter (section 7.1). |
| `artifact.gzip_invalid` | A gzip file is truncated, corrupt, or followed by other data (section 8.3). |
| `recipe.too_large` | A recipe file exceeds the size cap (section 11.1 rule 7). |
| `recipe.invalid_structure` | A recipe file is not TOML 1.0.0 within the limits that the first step of section 11.1 rule 7 sets, or does not fit the recipe model: a member is unknown, absent, or of the wrong type (section 11.1). |
| `recipe.invalid_id` | A selection ID does not match its source's grammar, or is out of range (section 11.2). |
| `recipe.invalid_name` | A recipe's name or version breaks its pattern (section 11.1). |
| `recipe.duplicate_source` | A recipe names one source ID twice (section 11.1). |
| `recipe.invalid_pin` | A recipe's `as_of` and `release` do not fit the source or its releases (section 11.3). |
| `recipe.invalid_selection` | A selection names a record set, file kind, or heading type the source does not have, states a part the source does not take, lacks a part it needs, or combines its parts wrongly. It is also raised when an ID list holds no ID, when a restriction holds no element, or when a query declaration is invalid (sections 11.2, 11.4, and 11.5). It is raised for a label that is a reserved ID, or that its registry assigns to no annotation. It is raised for a heading that upstream does not list for its heading type. It is raised for a source filter that breaks section 11.4 rule 8 or section 11.5 rule 5. |
| `registry.invalid` | A license registry breaks a rule of section 9.9: two of its rules can match one key, two of its license IDs differ only in letter case, a rule is malformed, or a rule lacks its citation. It is also raised when the registry's TOML text fails section 11.1 rule 7, step (a). |
| `lock.too_large` | A lockfile exceeds the size cap (section 13.1). |
| `lock.invalid_encoding` | A lockfile is not UTF-8, or starts with a byte-order mark (section 13.1). |
| `lock.invalid_json` | A lockfile is not JSON as restricted by section 13.1. |
| `lock.unsupported_version` | `lock_version` is an integer other than 1 (section 13.1). |
| `lock.snapshot_id_mismatch` | `snapshot_id` is not the digest of `content` (section 13.1), or two locks with one `snapshot_id` differ in what it covers (section 10.3). |
| `lock.licensing_id_mismatch` | `licensing_id` is not the digest of `licensing` (section 13.1), or two locks with one `licensing_id` differ in what it covers (section 10.3). |
| `lock.invalid_structure` | A lock has an unknown or absent member, a value of the wrong type or form, an unsorted array, or breaks a cross-field rule (section 9), other than a filename rule. |
| `lock.unsafe_name` | A lock breaks a filename rule of section 9.6: an artifact or retrieval manifest name is a string but not a filename, or two artifact names of one source are equal or differ only in ASCII letter case. |
| `lock.unknown_source` | An operation needs a source that the tool does not implement: a fetch planned from a lock (section 13.2), or the locking of a recipe that names the source (section 11.1). |
| `lock.unknown_transform` | An operation needs a transform, or a version of one, that the reader does not implement (section 13.2). |

When an input breaks more than one rule, section 13.1 fixes which condition is reported for a lockfile, and section 11.1 rule 7 fixes that a recipe file over the size cap is reported with `recipe.too_large`.
Elsewhere any condition that applies is a correct rejection.
Every rejected vector breaks exactly one rule, or more than one where a rule fixes the condition in this way.

Section 1.6 gives the exit code for each condition.
How provsnap's exception classes carry the conditions is the product's error model.

### 1.6 Exit Codes

When a provsnap command stops because an input was rejected, its exit code comes from provsnap's table of exit codes: 2 for a usage or input error, 4 for an integrity failure, 6 for an upstream failure.
The other codes of that table are not outcomes of a rejection under this document, except code 1 in rule 2 below.
The code depends on the condition and, for a data condition, on the **origin** of the rejected input.

- **User input:** the recipe, a file that the recipe names, a command argument, a license registry that the user supplies, or a lockfile given to a command.
- **Upstream:** bytes fetched from a source in this run.
- **Stored:** bytes that a lock pins and that are read back to be checked against it: a blob or a table in the store, a carrier file, or the contents of a bundle.
- **Provsnap itself:** something that provsnap ships or builds, which no user, upstream, or lock supplied.
  It is the schema of a built-in adapter, the keys that such an adapter gives a record, a registry that provsnap ships, or a lock that provsnap has just written.

Nineteen conditions have one exit code for the first three origins.
Sixteen name a fault in input that is always the user's.
Three name an integrity failure: something that a lock pins is not what the lock says.

| Condition | Exit code |
| --- | --- |
| `recipe.too_large`, `recipe.invalid_structure`, `recipe.invalid_id`, `recipe.invalid_name`, `recipe.duplicate_source`, `recipe.invalid_pin`, `recipe.invalid_selection` | 2 |
| `date.invalid_window` | 2 |
| `lock.too_large`, `lock.invalid_encoding`, `lock.invalid_json`, `lock.unsupported_version`, `lock.invalid_structure`, `lock.unsafe_name` | 2 |
| `lock.unknown_source`, `lock.unknown_transform` | 2 |
| `lock.snapshot_id_mismatch`, `lock.licensing_id_mismatch` | 4 |
| `index.lock_mismatch` | 4 |

Every other condition is a **data condition**: all of `canonical.*`, `schema.*`, `record.*`, and `sequence.*`, and `date.invalid`, `artifact.gzip_invalid`, `index.unsorted`, and `registry.invalid`.
Its exit code follows the origin:

| Origin | Exit code | Reason |
| --- | --- | --- |
| User input | 2 | The user's input is invalid. Examples: a query file that is not UTF-8; a declared column with an unknown type. |
| Upstream | 6 | Upstream served bytes that cannot be used. Examples: a truncated download; a response that does not fit the adapter's schema. Nothing is wrong with the lock or with the store. |
| Stored | 4 | Bytes that a lock pins do not decode, or do not fit their schema, so they cannot be what was locked. Examples: a blob in the store that is truncated; a table in a bundle with a null `_id`. |
| Provsnap itself | 1 | What was rejected is provsnap's own, so the fault is a defect in provsnap. This holds for every condition (rule 2). |

1. The condition is reported in every case.
   The origin only chooses the exit code.
2. The fourth origin comes first.
   A condition raised by what provsnap ships or builds itself, such as an invalid schema inside a built-in adapter or an invalid registry that provsnap ships, is a defect in provsnap and exits with code 1.
   This holds for every condition, the nineteen with one exit code included: their codes are fixed among the first three origins only.
   A lock that provsnap has just written and cannot read back is `lock.invalid_structure` with exit code 1, and not 2.
   This rule is about the 42 conditions of section 1.5, and about nothing else.
   An outcome that is not one of those conditions keeps the code that provsnap's table of exit codes gives it, wherever in provsnap it arises: an interrupt (130), a failure of the store (7), an upstream failure (6), drift (5), or a license block (3).
3. A lockfile inside a bundle is a lockfile given to a command.
4. Exit codes belong to provsnap's commands.
   Another program that verifies a lock reports the conditions in its own way.

Vector: `exit-codes`.

## 2. Encodings

### 2.1 SHA-256 and Digest Strings

The only hash function in lock version 1 is SHA-256.

A **digest string** is the seven ASCII characters `sha256:` followed by exactly 64 lowercase hexadecimal digits.
It matches `^sha256:[0-9a-f]{64}$`.
Every digest in a lock, in an index, and in a column whose role holds a digest is written this way.
Uppercase digits, a missing prefix, and surrounding whitespace are invalid.

The digest string of the empty byte string is `sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.

Inside a Merkle tree, node hashes are concatenated as raw 32-byte values, never as text (section 6.2).

### 2.2 Text and Unicode

1. A **string** is a finite sequence of Unicode scalar values: code points `U+0000` to `U+D7FF` and `U+E000` to `U+10FFFF`.
   A string that holds a surrogate code point (`U+D800` to `U+DFFF`) is invalid and is rejected with `canonical.invalid_unicode`.
   Bytes that are not well-formed UTF-8 are rejected with the same code at the boundary where they enter the system, and never reach a hash.
   That holds whether they come from a source, from the recipe file, or from a file that the recipe names.
   (A lockfile has its own code, section 13.1.)
2. A **byte-order mark** is the three bytes `0xEF 0xBB 0xBF` at the very start of a whole text input: the recipe file itself, a file that a recipe names, a line of the record carrier, a response body, or a lockfile.
   Such an input is rejected, with `canonical.invalid_unicode`, or with `lock.invalid_encoding` for a lockfile.
   The mark is never dropped.
   This rule applies to whole inputs only.
   It never applies to a string value: inside a value, at its start or anywhere else, `U+FEFF` is an ordinary character and is hashed as received (section 3.3).
3. Strings are **never normalized**.
   No rule in this document applies NFC, NFD, NFKC, or NFKD, changes letter case, trims whitespace, or replaces a character, except where a rule says so for ASCII bytes.
   Two strings that render alike in different normalization forms are different values and have different digests.
4. Every string that is hashed is encoded as UTF-8 (RFC 3629).
   No byte-order mark is added to it.
5. `U+0000` is a valid character in a string value.

Vectors: `str-nfc-e-acute`, `str-nfd-e-acute-not-normalized`, `str-post-unicode-15`, `str-leading-u-feff-kept`, `str-lone-high-surrogate-rejected`, `str-lone-low-surrogate-rejected`.

### 2.3 Canonical JSON

`JCS(v)` is the serialization that RFC 8785 (the JSON Canonicalization Scheme) defines, encoded as UTF-8.
This section restates the rules as lock version 1 uses them.
Where this section and RFC 8785 seem to differ, RFC 8785 governs, and the difference is a defect in this document.

#### 2.3.1 Value Domain

A JSON value is one of: `null`, `true`, `false`, a number, a string, an array of JSON values, or an object whose keys are distinct strings.

RFC 8785 treats every JSON number as a binary64 value, here called a **float**.
Lock version 1 narrows that in two places: a value of an `int` column and every number in a lock document is an **integer**, with the domain of section 2.3.2.
Everywhere else a number is a float: in a `float64` column, and in any other JSON value, such as a nested payload.
Both kinds serialize by the same rule, so an integer and a float of equal value produce the same bytes.

#### 2.3.2 Numbers

1. An integer MUST lie in the closed range -(2^53 - 1) to 2^53 - 1.
   Otherwise, it is rejected with `canonical.integer_out_of_domain`.
   It is written as its decimal digits, with a leading `-` when negative, and with no leading zeros, fraction, or exponent.
   Zero is `0`.
2. A float MUST be a finite IEEE 754 binary64 value.
   NaN and both infinities are rejected with `canonical.float_not_finite`.
3. A float is written as ECMAScript's `Number::toString` writes it in radix 10 (RFC 8785 section 3.2.2.3):
    - Zero of either sign is `0`.
      A sign appears only on a nonzero negative value.
    - Otherwise, let `m` be the absolute value.
      Let `n`, `k`, and `s` be integers such that `k >= 1`, `10^(k-1) <= s < 10^k`, the binary64 value nearest to `s * 10^(n-k)` is `m` (a value exactly halfway between two binary64 values counts as nearest to the one with the even significand), and `k` is as small as possible.
      If several `s` qualify, take the one for which `s * 10^(n-k)` is closest to `m`; if two are equally close, take the even one.
      Let `d` be the `k` decimal digits of `s`.
    - If `k <= n <= 21`: write `d`, then `n - k` zeros.
    - Else if `0 < n <= 21`: write the first `n` digits of `d`, a `.`, and the remaining `k - n` digits.
    - Else if `-6 < n <= 0`: write `0.`, then `-n` zeros, then `d`.
    - Else let `x = n - 1` be the exponent.
      Write the first digit of `d`; if `k > 1`, a `.` and the remaining digits; then the letter `e`; then `+` if `x >= 0` and `-` otherwise; then the decimal digits of the absolute value of `x`.
4. Consequences: the float 1.0 is `1`; 10000.0 is `10000`; -0.0 is `0`; 1e21 is `1e+21`; 0.000001 is `0.000001`; 1e-7 is `1e-7`.
   A float may exceed 2^53 - 1; the integer bound applies to integers only.

Vectors: `num-rfc8785-b*` (the 24 finite samples of RFC 8785 Appendix B), `num-int-1`, `num-float-1.0`, `num-float-10000.0`, `num-float-negative-zero`, `num-float-shortest-digits-tie`, `num-int-max`, `num-int-min`, `num-int-2pow53-rejected`, `num-int-neg-2pow53-rejected`, `num-int-uint64-max-rejected`, `num-float-nan-rejected`, `num-float-nan-payload-rejected`, `num-float-inf-rejected`, `num-float-neg-inf-rejected`.

#### 2.3.3 Strings

A string is written between two `"` characters.
Each character is written as follows.

| Character | Written as |
| --- | --- |
| `U+0022` (`"`) | Backslash, `"` |
| `U+005C` (backslash) | Backslash, backslash |
| `U+0008`, `U+0009`, `U+000A`, `U+000C`, `U+000D` | Backslash, then `b`, `t`, `n`, `f`, or `r` |
| Any other character below `U+0020` | Backslash, `u`, and the code point as four hexadecimal digits, with `a` to `f` in lowercase |
| Every other character | Itself, as UTF-8 |

So `/` is not escaped, `U+007F` is written as itself, and `U+2028` and every character outside the Basic Multilingual Plane are written as their UTF-8 bytes and never as an escape.

Vectors: `str-source-text-number`, `str-relation-prefix`, `str-empty`, `str-surrounding-whitespace`, `str-escapes`, `str-non-bmp`.

#### 2.3.4 Arrays and Objects

1. An array is `[`, its elements in order separated by `,`, and `]`.
   Canonicalization never reorders an array.
2. An object is `{`, its members separated by `,`, and `}`.
   Each member is the key written as a string, a `:`, and the value.
   Members are sorted by key.
   Keys are compared as sequences of UTF-16 code units, which differs from code-point order for characters outside the Basic Multilingual Plane.
3. No whitespace is written anywhere.
4. A key that is not a string is rejected with `canonical.type_mismatch`.
   A key that holds a surrogate code point is rejected with `canonical.invalid_unicode`.

In a record object and in a lock document every key is ASCII (sections 4.1 and 9.1), so there the order is plain ASCII byte order.
The UTF-16 rule matters when a provider's nested payload is stored as one string column that holds its RFC 8785 text (section 3.1).

Vectors: `obj-rfc8785-key-order`, `obj-rfc8785-sample`, `obj-empty-containers`, `obj-lone-surrogate-key-rejected`.

### 2.4 Dates and Timestamps

1. A **date string** has the form `YYYY-MM-DD`: four digits, `-`, two digits, `-`, two digits, all ASCII.
   It MUST name a real day of the proleptic Gregorian calendar with a year from 0001 to 9999.
   `2021-02-30`, `2021-9-29`, and `2021-09-29T00:00:00Z` are rejected with `date.invalid`.
2. Every date is a calendar date in UTC (section 12.1).
   A date has no time and no offset.
3. A `date32` value counts days from 1970-01-01, which is day 0.
   Its date string is the proleptic Gregorian date of that day.
   Values below -719162 (0001-01-01) or above 2932896 (9999-12-31) are rejected with `canonical.date_out_of_range`.
4. A **timestamp string** appears only in `context`.
   It has the form `YYYY-MM-DDTHH:MM:SSZ`, in UTC, with second precision and a literal `Z`.
   Its date part MUST be a date string, and its time MUST lie from `00:00:00` to `23:59:59`.

Vectors: `val-date32`, `val-date32-epoch`, `val-date32-before-epoch`, `val-date32-leap-day`, `val-date32-first`, `val-date32-last`, `val-date32-year-10000-rejected`, `date-year-0000-rejected`, `date-february-30-rejected`, `date-without-padding-rejected`, `date-with-time-rejected`.

### 2.5 ASCII-Only Operations

Wherever this document changes or classifies characters, it does so on ASCII bytes with a stated list.
"ASCII lowercase" maps the bytes 0x41 to 0x5A (`A` to `Z`) onto 0x61 to 0x7A and changes nothing else; "ASCII uppercase" is the inverse.
"ASCII digit" means 0x30 to 0x39.
No rule depends on a Unicode property table, so no digest depends on the Unicode version of an interpreter.

### 2.6 Nesting Limit

Every JSON text that this document asks an implementation to parse nests at most 32 deep: a lockfile, a nested payload, a line of the record carrier, and a schema description.
The top-level value is at depth 1, and only arrays and objects add a level.
A text that nests deeper is rejected: with `lock.invalid_json` when it is a lockfile (section 13.1), and with `canonical.nesting_too_deep` otherwise.
An implementation MUST report this condition and MUST NOT fail in another way, such as by exhausting its stack.

A valid line of the record carrier nests 2 deep at most, and a valid schema description 3 deep.
A deeper text of either kind breaks another rule as well, and either condition is a correct rejection (section 1.5).

Section 11.1 rule 7 puts the same cap on the values of a TOML text, and a cap of 32 on the parts of each of its keys, with a condition of its own.

Vectors: `payload-nesting-32`, `payload-nesting-33-rejected`.

## 3. The Value Mapping

### 3.1 The Type Vocabulary

Every column that a schema description holds, hashed or not, has one of ten type names: the five scalar names `bool`, `int`, `float64`, `string`, and `date32`, and the five list names `list<bool>`, `list<int>`, `list<float64>`, `list<string>`, and `list<date32>`.
The vocabulary is closed.

| Type name | Values | Arrow logical types that carry it |
| --- | --- | --- |
| `bool` | true, false | `bool` |
| `int` | Integers from -(2^53 - 1) to 2^53 - 1 | `int8`, `int16`, `int32`, `int64`, `uint8`, `uint16`, `uint32`, `uint64` |
| `float64` | Finite binary64 values | `float64` (also called `double`) |
| `string` | Strings (section 2.2) | `string`, `large_string`, `string_view`, and a dictionary whose values are one of those |
| `date32` | Days from 0001-01-01 to 9999-12-31 | `date32` |
| `list<T>` | Finite sequences of non-null `T`, for `T` one of the five scalar types above | `list` whose value type carries `T` |

1. One type name covers every Arrow type in its row.
   The width and signedness of an integer, the offset width of a string, and dictionary encoding never affect a digest.
2. The name of a list's item field and that field's nullability flag are ignored.
   The name is usually `item` or `element`, but it may be any string, such as one with spaces or punctuation, or the empty string.
   An implementation MUST NOT reject a list because of the name of its item field.
3. Every other Arrow type is **not allowed** in any column: `null`, `float16`, `float32`, `date64`, timestamps, times, durations, intervals, decimals, binary types, `struct`, `map`, unions, `large_list`, `fixed_size_list`, list views, lists of lists, dictionaries of anything but strings, and extension types.
   A schema that uses one is rejected with `schema.invalid_field`.
4. A nested provider payload is stored as one `string` column whose value is the RFC 8785 text of the payload (section 3.4).

Vectors: `type-*`.

Those vectors name each Arrow type as pyarrow's `str()` spells it, for example `double` for `float64` and `list<item: int32>` for a list of 32-bit integers.
In that spelling the name of the item field is everything between `list<` and the last `: `.
Where that could be misread, the vector also gives the name in `item_field_name`.

### 3.2 The Mapping

A typed value maps to a JSON value as follows.
The mapping is directed by the column's declared type, never by the value.

| Declared type | Value | JSON value | Notes |
| --- | --- | --- | --- |
| Any | null | `null` | Only in a nullable column; otherwise `canonical.null_not_allowed`. |
| `bool` | true or false | `true` or `false` | |
| `int` | An integer in the domain | A number (section 2.3.2) | Out of range: `canonical.integer_out_of_domain`. |
| `float64` | A finite binary64 value | A number (section 2.3.2) | NaN or an infinity: `canonical.float_not_finite`. -0.0 becomes `0`. |
| `string` | A string | A string with exactly the same code points | Invalid: `canonical.invalid_unicode`. The empty string is a value and differs from null. |
| `date32` | A day count | The date string (section 2.4) | |
| `list<T>` | A sequence | An array of the mapped elements, in order | A null element: `canonical.null_not_allowed`. The empty list is `[]` and differs from null. |

1. A value whose form does not fit the declared type, such as a float in an `int` column, a number in a `string` column, or a string in a `float64` or `int` column, is rejected with `canonical.type_mismatch`.
2. The mapping never sorts a list.
   An adapter that emits a list which is a set by meaning MUST sort it before the mapping, by byte order for strings and by value for numbers and dates, and MUST remove duplicates.
3. These rules apply to every column.
   A value in an unhashed column MUST be in the same domain, although it enters no digest.

Vectors: `val-null`, `val-bool-true`, `val-bool-false`, `val-int-zero`, `val-int-negative`, `val-int-cid`, `val-float-22.9`, `val-float-0.1`, `val-float-integral`, `val-list-int`, `val-list-string-order-kept`, `val-list-empty`, `val-list-null`, `val-list-date32`, `val-list-null-element-rejected`, `val-null-in-non-nullable-rejected`.

### 3.3 Schema-Declared Typing

The record-set schema fixes each column's type, and **every source is parsed into that type**.
The same upstream value therefore hashes alike whichever path fetched it.

A writer converts a source value to the declared type by these rules and no others.
Two grammars are used:

- **Decimal text** matches `-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?`.
  This is the number grammar of RFC 8259.
- **Integer text** matches `-?(0|[1-9][0-9]*)` and is not `-0`.

| Declared type | Source form | Rule |
| --- | --- | --- |
| `string` | Text | The exact characters the source carries, after the source format's own decoding (for example JSON string escapes) and nothing else. No trimming, no case change, no reformatting. |
| `string` | A number (a JSON number, or a binary number) | Rejected with `canonical.type_mismatch`. A number is never formatted into a string column. |
| `float64` | A binary64 value | The value. |
| `float64` | Decimal text | The binary64 value nearest to the exact decimal value, with ties going to the even significand. If that value is an infinity: `canonical.float_not_finite`. Text outside the grammar, such as `NaN`, `0x1p3`, `.5`, or `+1.5`: `canonical.type_mismatch`. |
| `float64` | An integer | The value its decimal text gives: the nearest binary64 value, with ties going to the even significand. If that value is an infinity: `canonical.float_not_finite`. |
| `int` | A binary integer | The value. |
| `int` | Integer text | Its value. Text outside the grammar, such as `0042`, `-0`, or `5.0`: `canonical.type_mismatch`. A value outside the integer domain: `canonical.integer_out_of_domain`, whatever the length of the text. Text of thousands of digits is reported so; an implementation MUST NOT fail in another way, such as on a limit of its own integer conversion. |
| `int` | A float, or text with a fraction or exponent | Rejected with `canonical.type_mismatch`, even when the value is integral. |
| `bool` | A source boolean | The value. |
| `date32` | Text of the form `YYYY-MM-DD` | The day it names (section 2.4). |
| `list<T>` | A source list or array | Each element is converted by the rule for `T`, and the order is kept. A null element: `canonical.null_not_allowed`. |

1. A JSON number token in a source response is text: decimal text for a `float64` column, and integer text for an `int` column.
   So the token `-0` is `0` in a `float64` column and is rejected in an `int` column, and the token `5.0` is rejected in an `int` column, both with `canonical.type_mismatch`.
2. An integer and its decimal text convert to the same `float64`.
   A value that upstream holds as an integer therefore hashes alike whether a path delivers it as a binary integer or as digits.
3. An adapter whose source writes a type in another form (for example a date as an object of three numbers, or a boolean as 0 and 1) states the conversion in its decision record.
   The conversion MUST be exact and MUST NOT depend on locale or on the fetch path.
4. A column that any supported fetch path can supply only as a number MUST be declared `float64` or `int`.
   A column declared `string` MUST be available as identical text on every supported fetch path.

Examples (informative).
PubChem writes molecular weights as text such as `"314.4"` and `"78.50"`; a `string` column keeps them verbatim, trailing zeros included.
PubChem writes `XLogP` as a JSON number and the bulk file writes it as text; a `float64` column hashes both by value, so `1.2` and `"1.2"` in the two sources give one digest, and `-1.000` hashes as `-1`.

Vectors: `val-float-from-text-1.2`, `val-float-from-text-trailing-zeros`, `val-float-from-text-rounding`, `val-float-from-int`, `val-float-from-int-rounded`, `val-float-from-int-overflow-rejected`, `val-float-from-text-overflow-rejected`, `val-float-from-text-nan-rejected`, `val-float-from-text-hex-rejected`, `val-float-from-text-no-leading-digit-rejected`, `val-float-from-text-plus-sign-rejected`, `val-int-from-text`, `val-int-from-text-leading-zero-rejected`, `val-int-from-text-negative-zero-rejected`, `val-int-from-text-fraction-rejected`, `val-int-from-text-out-of-domain-rejected`, `val-int-from-text-5000-digits-rejected`, `val-list-from-source-elements`, `val-list-from-source-null-element-rejected`, `val-int-from-float-rejected`, `val-string-from-number-rejected`.

### 3.4 Source-Text Columns and Computed Values

1. A **source-text column** is a `string` column that holds a quantity exactly as the source wrote it, such as `"314.06128010"` or `">10000"`.
   It is hashed verbatim.
2. A number that provsnap computes, such as a parsed form of a source-text value or a length, never enters a record hash.
   It sits in a column declared `hashed: false` (section 4.4).
3. A column that only one fetch path can supply is declared `hashed: false`.
   Examples: a per-record method name that only the bulk file states; the reference number and heading path of a PubChem annotation, which only one endpoint returns.
4. A **nested payload** is a JSON value from a provider that is kept whole in one `string` column.
   The column's value is the payload's RFC 8785 text, made as follows.
   The payload is parsed as JSON under RFC 8259.
   An object that has one key twice is rejected with `canonical.duplicate_key`; keys are compared after their escapes are decoded.
   Text that is not JSON, including the tokens `NaN` and `Infinity`, is rejected with `canonical.type_mismatch`.
   Every number token is decimal text and becomes the nearest binary64 value (section 3.3).
   So an integer beyond 2^53 can lose its last digits and a trailing zero is not kept.
   A token that rounds to an infinity is rejected with `canonical.float_not_finite`; that includes an integer token of any length.
   The parsed value is then serialized by section 2.3.
   A payload nests at most 32 deep (section 2.6).
   A value whose exact digits matter MUST NOT be left inside a nested payload; the adapter gives it a column of its own.
5. When a payload is the whole body of a response, that body is a whole text input, and section 2.2 applies to it first: a body that starts with a byte-order mark is rejected with `canonical.invalid_unicode`.
   Payload text that is taken from inside a larger value and begins with `U+FEFF` is not a whole text input; it is not JSON, and is rejected with `canonical.type_mismatch`.

Vectors: `payload-canonical`, `payload-duplicate-key-rejected`, `payload-number-overflow-rejected`, `payload-integer-5000-digits-rejected`, `payload-not-json-rejected`, `payload-body-bom-rejected`, `payload-text-leading-u-feff-rejected`.

### 3.5 The Record Carrier

A verifier receives each record set as a schema description and a file of records.
This section is normative for the verifier role, and for any program that writes such a file.

1. The schema description is one JSON document of the form `{"fields": [...]}` (section 5.1).
2. The records are JSON Lines in UTF-8 with no byte-order mark: one record per line, and each line is one JSON object followed by a linefeed (0x0A).
   An empty record set is an empty file.
   Records may be in any order.
   JSON whitespace before or after the object on a line is allowed, so a carriage return before the linefeed is harmless.
   A file that is not empty and does not end with a linefeed, and a file with a line that holds nothing but JSON whitespace, are rejected with `canonical.type_mismatch`.
   Two records with one `_id` are rejected with `record.duplicate_id`.
3. Each object has one member for every column in the schema description, and the member `_license`.
   It may also have members for the other five reserved columns of section 4.1, which a verifier ignores.
   Any other member, a missing member, or one member twice is rejected with `record.column_mismatch`.
   A line that is valid JSON but is not an object, such as an array, a string, a number, `true`, `false`, or `null`, holds none of the members and is rejected with the same condition, `record.column_mismatch`.
   Only text that is not JSON at all is a `canonical.type_mismatch`.
   `_license` is a JSON string that is one license ID (section 9.9); anything else, including null and a number token, is rejected with `record.invalid_value`.
4. Each value has the JSON form that the mapping of section 3.2 gives it, and is read back by its column's declared type:

| Declared type | JSON form | Read as |
| --- | --- | --- |
| Any, in a nullable column | `null` | null |
| `bool` | `true` or `false` | The value |
| `int` | A number token | Integer text (section 3.3) |
| `float64` | A number token | Decimal text (section 3.3) |
| `string` | A string | The string |
| `date32` | A string | A date string (section 2.4) |
| `list<T>` | An array of the forms of `T` | The list |

5. A value in any other form, such as a string in a `float64` column or a number token in a `string` column, is rejected with `canonical.type_mismatch`.
   A malformed date string is rejected with `date.invalid`.
6. A line that is not well-formed UTF-8, or that starts with a byte-order mark, is rejected with `canonical.invalid_unicode`.
   A line that is not JSON is rejected with `canonical.type_mismatch`.
7. A program that writes a carrier SHOULD write each `float64` in the form of section 2.3.2.
   A reader accepts any decimal text: two tokens that convert to one binary64 value are one value.
   NaN and the infinities have no form, and no column may hold them.

From a carrier file a verifier computes the record count, the data root, and the license root of the record set (section 6).

The `record` and `records` members in `lock-v1-vectors.json` give each column's value in its carrier form, already parsed, so their number tokens are not visible.
They are inputs of the record hash (section 4.3), for which the six reserved columns are optional: `_license` may be absent there.
Only the `carrier_line`, `carrier_line_hex`, and `carrier_file_text` inputs are carrier lines, and those must hold `_license`.

Vectors: `carrier-*`.

## 4. Record Hash

### 4.1 Columns and Names

1. A column name MUST match `^[a-z_][a-z0-9_]{0,63}$`.
   Otherwise: `schema.invalid_name`.
2. Column names MUST be unique within a record set.
   Otherwise: `schema.duplicate_name`.
   A writer MUST check uniqueness on the table it was given, before any step that could merge or drop a duplicated column.
3. Names that start with `_` are reserved for this document.
   A stored record set has exactly these nine reserved columns:

| Column | Type | Nullable | Hashed | In the schema description | Meaning |
| --- | --- | --- | --- | --- | --- |
| `_id` | `string` | no | yes | yes | The record's stable key (section 4.2). |
| `_public_on` | `date32` | yes | yes | yes | First day the record was public at its source (section 12.2). |
| `_public_precision` | `string` | no | yes | yes | `day`, `month`, `year`, or `unknown`. |
| `_source` | | | no | no | The adapter ID. |
| `_release` | | | no | no | The source release the record came from. |
| `_artifact` | | | no | no | The artifact the record was parsed from. |
| `_license` | `string` | no | no | no | The record's license ID (section 9.9). It enters the license root. |
| `_license_rule` | | | no | no | The registry rule that assigned the license. |
| `_record_sha256` | `string` | no | no | no | The record hash, as a digest string. It enters the data root. |

4. Every other column is defined by the adapter.
   Its name MUST NOT start with `_`.
   A schema description that holds a field for one of the six columns marked "no" above, or for any other name that starts with `_`, is rejected with `schema.invalid_name`.

Vectors: `schema-duplicate-name-rejected`, `schema-uppercase-name-rejected`, `schema-hyphen-name-rejected`, `schema-non-ascii-name-rejected`, `schema-reserved-prefix-rejected`, `schema-license-column-described-rejected`.

### 4.2 The `_id`

1. An `_id` is never null; a null is rejected under section 3.2, because the column is not nullable.
   An `_id` MUST be ASCII, MUST be 1 to 255 bytes long, and MUST match `^[a-z0-9][a-z0-9._-]*:[\x21-\x7e]+$`: a prefix, the first colon, and a local part of printable ASCII characters with no space.
   Otherwise: `record.invalid_id`.
2. An `_id` MUST be unique within its record set (section 6.1).
3. An `_id` MUST be built only from identifiers that upstream assigns.
   It MUST NOT depend on row position, fetch order, batch, or a hash of the record's content.
4. The prefix is a Bioregistry prefix where one exists, as in `pdb:pdb_00006oav`.
   Where none exists, the prefix is `<source>.<record set in the singular>`: a record set `demo.items` would use `demo.item:`.
5. The template of each record set's `_id` is fixed by its adapter's decision record.
   A template joins **components**.
   A component that is an integer is written as its decimal digits (section 2.3.2).
   A component that is text and could hold anything but the unreserved characters `A-Z`, `a-z`, `0-9`, `-`, `.`, `_`, and `~` is percent-encoded: each byte of its UTF-8 form that is not one of those characters is written as `%` and two uppercase hexadecimal digits (RFC 3986 section 2.1).
   An empty component is rejected with `record.invalid_id`.
6. Records are ordered by `_id` in byte order wherever this document orders them.

Vectors: `rec-id-without-prefix-rejected`, `rec-id-with-space-rejected`, `rec-id-non-ascii-rejected`, `rec-id-too-long-rejected`.

### 4.3 The Record Object and the Record Hash

For one record of a record set with a valid schema description (section 5):

1. The record MUST have a value, possibly null, for every column in the schema description.
   It MUST NOT have a column that is neither described nor one of the six reserved columns outside the description.
   Otherwise: `record.column_mismatch`.
   The six reserved columns are not inputs of the record hash: they may be present or absent, and their values are ignored.
2. Every value is checked and mapped by section 3.2 under its column's declared type and nullability.
3. The **record object** is the JSON object with one member for each column whose field has `hashed: true`: the key is the column name and the value is the mapped value.
   Nothing else is a member.
   `_id`, `_public_on`, and `_public_precision` are always members, because their fields are always hashed (section 5.4).
4. The **record hash** is `_record_sha256 = digest(JCS(record object))`.

The record hash depends on the record alone.
It does not cover the record set's name, the schema hash, the source, the release, or the fetch path.
The same record fetched in batches of any size, in any order, from any supported path, has one hash.

Example (informative).
With the schema of vector `schema-compounds`, the record

```json
{"_id": "pubchem.compound:10", "_public_on": "2005-03-26", "_public_precision": "day", "charge": 0,
 "exact_mass": "30.04690", "smiles": "CC", "xlogp": 1.8, "xlogp_variant": "XLOGP3",
 "_source": "pubchem", "_release": null, "_artifact": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
 "_license": "LicenseRef-NCBI-public-domain", "_license_rule": "pubchem.compounds.default"}
```

has the canonical bytes

```text
{"_id":"pubchem.compound:10","_public_on":"2005-03-26","_public_precision":"day","charge":0,"exact_mass":"30.04690","smiles":"CC","xlogp":1.8}
```

Its record hash is `sha256:23896d682ffb2fd902c4bda9049cc1348d0de43725d309da0c499c99cff9e36c`.
The column `xlogp_variant` is unhashed and the last five are reserved, so none of them appears.

Vectors: `rec-compound`, `rec-compound-hashed-changed`, `rec-compound-float-given-as-integer`, `rec-polymer-entity`, `rec-null-id-rejected`, `rec-missing-column-rejected`, `rec-unknown-column-rejected`, `rec-nan-in-hashed-column-rejected`.

### 4.4 Columns Outside the Hash

1. A column whose field has `hashed: false` is outside the record hash.
   Changing its value never changes `_record_sha256`.
2. `_source`, `_release`, `_artifact`, `_license`, `_license_rule`, and `_record_sha256` are always outside the record hash.
   They are not part of the schema description, and no adapter can make them hashed.
3. `_license` is covered by the license root (section 6.4) and by nothing else.
   `_source`, `_release`, `_artifact`, and `_license_rule` are covered by no digest in the lock.
4. The value domain of section 3.2 still applies to unhashed columns that the schema describes.

Vectors: `rec-compound-unhashed-changed`, `rec-nan-in-unhashed-column-rejected`.

### 4.5 Nulls

Every hashed column is always a member of the record object.
A null value is written as `null`; a member is never omitted.
There is no distinction between "absent" and "null".

Vectors: `rec-compound-nulls`, `rec-activity-undated`.

## 5. Schema Description and the `schema_sha256` Digest

### 5.1 The Description

The **schema description** of a record set is the JSON object

```text
{"fields": [ <field>, ... ]}
```

It has exactly one member, `fields`; any other member is rejected with `schema.invalid_field`.
It holds one field object for `_id`, `_public_on`, `_public_precision`, and each adapter-defined column, hashed or not.
It holds no field for the six reserved columns that section 4.1 marks as outside the description.
In the canonical description the array is sorted by `name` in byte order.
The order of columns in a table, and the order in which a description was given, do not matter.

The description is independent of any library's schema format.
How a table file carries it is defined with the table format, outside this document.
A record set without its description cannot be verified: a verifier MUST reject it with `schema.missing` and MUST NOT guess a description.

Vector: `rec-schema-missing-rejected`.

### 5.2 Field Attributes

Every field object has exactly these five members, plus the members its role requires and no others.
A field with any other set of members is rejected with `schema.invalid_field`.

| Member | Type | Constraint |
| --- | --- | --- |
| `name` | string | A column name (section 4.1). |
| `type` | string | One of the ten type names of section 3.1, spelled exactly, for example `list<int>`. |
| `nullable` | boolean | Whether a value may be null. |
| `hashed` | boolean | Whether the column enters the record hash. |
| `role` | string or null | A role from section 5.3, or `null` when the column has none. |

| Role | Additional members | Constraint |
| --- | --- | --- |
| `property` | `unit`, `method` | Both are nonempty strings. `unit` is the unit of the quantity, with `"1"` for a dimensionless one. `method` names how the value was computed or measured. |
| `ref` | `ref_to` | The name of the record set whose `_id` values the column holds (section 9.7 gives the grammar). |
| `date.public` | `basis`, `bound`, `accession` | `basis` is a nonempty string that names the upstream field the date comes from. `bound` is `exact` or `lower_bound` (section 12.5). `accession` is a boolean: true when the date is the day the record entered this source, so that no record added later can carry an earlier date (section 12.4). |
| `date.deposited`, `date.modified` | `basis`, `bound` | As above. |
| `sequence.digest` | `digest_of`, `molecule_type_column` | Each is the name of another field of the same description (section 5.4). |

Attribute strings are valid strings (section 2.2) and are hashed as written.
A member that must be a string, a boolean, or null and holds another JSON type is rejected with `schema.invalid_field`: the number `1` is not the unit `"1"`.
This holds for every member, `type`, `role`, and the two pointers of a `sequence.digest` field included.
A `digest_of` or `molecule_type_column` that is not a string is a `schema.invalid_field`; one that is a string but names no fitting column breaks a role rule, which is a `schema.role_rule` (sections 5.4 and 7.3).
The empty string is a string, so an empty `digest_of` is a `schema.role_rule`.
Changing any attribute changes `schema_sha256`.

Vectors: `schema-float32-rejected`, `schema-unknown-role-rejected`, `schema-property-without-unit-rejected`, `schema-unit-on-plain-column-rejected`, `schema-unit-number-rejected`, `schema-digest-of-number-rejected`, `schema-molecule-type-column-array-rejected`, `schema-digest-of-empty-rejected`.

### 5.3 Roles

The role vocabulary is closed.

| Role | The column holds | Allowed types |
| --- | --- | --- |
| `key` | The record's `_id` | `string` |
| `ref` | The `_id` of a record in another record set | `string`, `list<string>` |
| `molecule.smiles` | A string in SMILES notation | `string` |
| `molecule.inchi` | An InChI string | `string` |
| `molecule.inchikey` | An InChIKey | `string` |
| `sequence.protein` | A residue string of a protein | `string` |
| `sequence.nucleotide` | A residue string of a nucleic acid | `string` |
| `sequence.polymer` | A residue string whose molecule type is given per record | `string` |
| `sequence.digest` | A sequence digest (section 7) | `string` |
| `structure.file` | The `content_sha256` of a coordinate file, as a digest string | `string` |
| `date.public` | The record's first-public date | `date32` |
| `date.deposited` | A deposit date | `date32` |
| `date.modified` | A modification date | `date32` |
| `property` | A computed or measured quantity | `int`, `float64`, `string` |
| `taxon` | An NCBI Taxonomy ID, or a sorted list of them | `int`, `list<int>` |

`sequence.polymer` is an addition of this draft (section 15, item 19).
The other fourteen roles are the plan's.

### 5.4 Role Rules

A description that breaks one of these rules is rejected with `schema.role_rule`.

1. Exactly one field has the role `key`.
   It is `_id`, with type `string`, `nullable: false`, and `hashed: true`.
2. Exactly one field has the role `date.public`.
   It is `_public_on`, with type `date32`, `nullable: true`, and `hashed: true`.
3. The field `_public_precision` is present, with type `string`, `nullable: false`, `hashed: true`, and `role: null`.
4. A field's type is one that section 5.3 allows for its role.
5. A field with the role `sequence.digest` follows section 7.3, which fixes what its two pointers hold: `digest_of` is `sequence`, a field whose role is `sequence.protein`, `sequence.nucleotide`, or `sequence.polymer`; and `molecule_type_column` is `molecule_type`, a field of type `string` with `nullable: false` and `hashed: true`.

Some rules bind values.
A record that breaks one is rejected with `record.invalid_value`, or with the code named.

6. `_public_precision` is one of `day`, `month`, `year`, `unknown`, and agrees with `_public_on` as section 12.2 requires.
   A breach of either part is a `date.invalid`.
7. A non-null value in a `key` or `ref` column, and each element of a `ref` list, matches the `_id` grammar (`record.invalid_id`).
8. A non-null value in a `structure.file` column is a digest string.
9. A non-null value in a `sequence.digest` column equals the sequence digest (section 7.1) of the value in the `digest_of` column of the same record, and that value is not null.
   If section 7.1 rejects that value, the record is rejected with the code of section 7.1.
10. In every record of a schema with a `sequence.digest` field, whether or not the digest is null, the value in the `molecule_type_column` is one of `protein`, `dna`, `rna`, `na_hybrid`, `other`.
11. A non-null value of a `taxon` column of type `list<int>` is sorted in ascending order and has no repeats.

Vectors: `schema-second-key-rejected`, `schema-unhashed-id-rejected`, `schema-missing-precision-rejected`, `schema-digest-without-sequence-rejected`, `rec-sequence-digest-mismatch-rejected`, `rec-unknown-molecule-type-rejected`, `rec-sequence-rejected-under-digest-rejected`, `rec-taxon-ids-unsorted-rejected`, `rec-taxon-ids-repeated-rejected`.

### 5.5 `schema_sha256`

`schema_sha256 = digest(JCS(canonical description))`, where the canonical description is a valid description with `fields` sorted by `name`.

Example (informative).
The canonical bytes of vector `schema-entries` are

```text
{"fields":[{"hashed":true,"name":"_id","nullable":false,"role":"key","type":"string"},{"accession":true,"basis":"initial release date of the entry","bound":"exact","hashed":true,"name":"_public_on","nullable":true,"role":"date.public","type":"date32"},{"hashed":true,"name":"_public_precision","nullable":false,"role":null,"type":"string"},{"basis":"deposit date of the entry","bound":"exact","hashed":true,"name":"deposited_on","nullable":true,"role":"date.deposited","type":"date32"},{"hashed":true,"name":"title","nullable":true,"role":null,"type":"string"}]}
```

Its `schema_sha256` is `sha256:d0a7bd2334a167c8230510e176a4a03ef37922699c87d3b3931d90cbc518489d`.

Vectors: `schema-compounds`, `schema-polymer-entities`, `schema-entries`, `schema-activities`, `schema-files`, `schema-entries-field-order-ignored`, `schema-entries-hashed-flag-changed`, `schema-entries-nullable-changed`, `schema-entries-type-changed`.

## 6. Index, Roots, and the Record-Set Digest

### 6.1 The Index

The **index** of a record set is the table with one row per record and the five columns `_id`, `_record_sha256`, `_public_on`, `_public_precision`, and `_license`, ordered by `_id` in byte order.

1. `_id` values MUST be unique.
   Two rows with one `_id` are rejected with `record.duplicate_id`.
2. `_record_sha256` and `_license` are never null.
   `_record_sha256` is a digest string (section 2.1), and `_license` is one license ID (section 9.9).
   Rule 4 gives the condition for a value that is neither.
3. The index adds no field to the lock.
   Both roots, the record count, and the license counts of a record set are computable from its index alone, so an index can be checked against a lock without the records.
4. `_record_sha256` and `_license` are not described columns, so section 3.2 does not apply to them.
   Each has one rule and one code: a `_record_sha256` that is not a digest string, and a `_license` that is not a license ID, are each a `record.invalid_value`, whatever the wrong value is: null, a number, or another string.
   The same holds for `_license` on a carrier line (section 3.5).
   An `_id` in an index is checked as it is in a record (sections 3.2 and 4.2).
5. **A stored index is in order.**
   An index that is stored, or handed from one operation to another, is in strictly ascending `_id` byte order.
   An operation that reads an index in one pass MUST check that order as it reads: a diff of two indexes (Appendix G) and the check of rule 6 are such operations.
   A row whose `_id` equals the `_id` of the row before it is rejected with `record.duplicate_id`.
   A row whose `_id` sorts before the `_id` of the row before it is rejected with `index.unsorted`.
   Sections 6.3 and 6.4 define each root over the set of rows, whatever order they arrive in.
   So an operation that only computes a root from rows it holds may accept any order, and it then finds a repeated `_id` wherever it is (rule 1).
6. **An index and its lock.**
   An index is the index of a lock's record set only when its number of rows equals `records`, its data root equals `root_sha256`, and its license root equals `license_root_sha256`.
   An index that disagrees with the lock it is presented with is rejected with `index.lock_mismatch`.
   This is an integrity failure (section 1.6).
   An operation that does not compute the roots reports the same condition when it shows the disagreement another way; for example, when a diff finds a changed record in two indexes whose locks give one data root.

Vectors: `root-duplicate-id-rejected`, `root-bad-record-hash-rejected`, `root-bad-license-rejected`, `root-null-license-rejected`, `root-number-as-record-hash-rejected`, `root-null-record-hash-rejected`, `root-uppercase-record-hash-rejected`, `root-number-as-license-rejected`, `root-empty-license-rejected`, `root-null-id-rejected`, `root-number-as-id-rejected`, `index-check`, `index-check-*`.

### 6.2 The Merkle Tree Hash

Both roots use the Merkle Tree Hash of RFC 6962 section 2.1 with SHA-256.
For an ordered list of `n` byte strings `D = d(0), ..., d(n-1)`:

1. If `n = 0`: `MTH(D) = SHA-256()`, the hash of the empty byte string.
2. If `n = 1`: `MTH(D) = SHA-256(0x00 || d(0))`.
3. If `n > 1`: let `k` be the largest power of two smaller than `n`, so that `k < n <= 2k`.
   Then `MTH(D) = SHA-256(0x01 || MTH(d(0), ..., d(k-1)) || MTH(d(k), ..., d(n-1)))`.

Points an implementation must get right:

- The inputs `MTH(...)` in rule 3 are raw 32-byte digests.
  They are never written as hexadecimal text before hashing.
- The byte `0x00` precedes every leaf and the byte `0x01` precedes every pair.
  They are never omitted.
- For an odd count nothing is duplicated and nothing is padded.
  With three leaves, `k = 2`: the root is `SHA-256(0x01 || MTH(d(0), d(1)) || SHA-256(0x00 || d(2)))`.
  With five leaves, `k = 4`: the left subtree holds four leaves and the right subtree is the single fifth leaf.
- The order of leaves is part of the input.
  This document always fixes it.

Vectors: `mth-ct-*`, which reproduce the roots of the Certificate Transparency reference test data for one to eight leaves.

### 6.3 The Data Root

For a record set with `n` records, order the index rows by `_id` in byte order.
For row `i`, the leaf data is

```text
d(i) = JCS([_id, _record_sha256])
```

It is a JSON array of exactly two strings: the `_id`, then the record hash as a digest string with its `sha256:` prefix.
The **data root** is `root_sha256 = "sha256:" || hex(MTH(d(0), ..., d(n-1)))`.

1. The data root of an empty record set is `sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.
2. Row order, batch size, and file layout of the table never matter, because the leaves are ordered by `_id` before hashing.
3. `_id` values are ordered as bytes.
   `pubchem.compound:10` comes before `pubchem.compound:2`, and `demo.item:B` comes before `demo.item:a`: the order is by byte value, with no case folding.

Example (informative).
For vector `root-data-3` the three leaves are

```text
["demo.item:1","sha256:9a521f092acf9ea491c75768722bb3e3a87748e3273b3164f4b9d6ea7ad87869"]
["demo.item:2","sha256:e731dbafe4061f37e96667a703f8d96d68573cb5a4466684f4e38459a05943a6"]
["demo.item:3","sha256:0a2e8e2eb1d56412c0d7d63190b7c57114df83e9658c5ee874b8374dd271c1b8"]
```

The data root is `sha256:502467397b466262387fb9259d86afceceef6e2fdadb098fcea9eb8728bb44f3`.
The vector also lists four digests that common mistakes produce for the same input.

Vectors: `root-data-0`, `root-data-1`, `root-data-2`, `root-data-3`, `root-data-5`, `root-data-8`, `root-data-5-rows-shuffled`, `root-data-byte-order-not-case-folded`, `root-data-compounds`, `root-data-entries`, `root-data-files`, `root-data-activities`.

### 6.4 The License Root

The **license root** is computed in the same way over the same rows in the same order, with the leaf data

```text
d(i) = JCS([_id, _license])
```

and is written `license_root_sha256`.
It changes when any record's license changes, when a record is added or removed, and at no other time.
A change of license never changes the data root.

Vectors: `root-license-compounds`, `root-license-entries`, `root-license-entries-one-license-changed`, `root-license-files`, `root-license-activities`.

### 6.5 The Record-Set Digest

The **record-set digest** identifies one record set with its schema and its license assignments:

```text
record-set digest = digest(JCS({"license_root_sha256": L, "root_sha256": R, "schema_sha256": S}))
```

Here `R`, `S`, and `L` are the data root, the schema hash, and the license root as digest strings.
The object has exactly these three members.
The record-set digest is not a member of the lock; it is derived from one entry of `content.record_sets` and the matching entry of `licensing.record_sets`.
Tables are stored under it.

Vector: `record-set-digest-entries`.

## 7. The Sequence Digest

### 7.1 The Digest

The sequence digest of a residue string, written `sequence_sha256`, is computed as follows.

1. The input is a string (section 2.2).
   Take its UTF-8 bytes.
2. Remove every byte that is one of the six ASCII whitespace bytes: 0x20 (space), 0x09 (tab), 0x0A (line feed), 0x0D (carriage return), 0x0C (form feed), 0x0B (vertical tab).
3. Replace each byte from 0x61 to 0x7A (`a` to `z`) with the byte 0x20 lower (`A` to `Z`).
4. Every remaining byte MUST be from 0x41 to 0x5A (`A` to `Z`).
   Any other byte, including every byte of a non-ASCII character, is rejected with `sequence.invalid_character`.
   Nothing is stripped or replaced to make a sequence pass.
5. If no byte remains: `sequence.empty`.
6. `sequence_sha256 = digest(the remaining bytes)`.

The input is the source's one-letter sequence in its canonical form, in which a modified residue is written as its parent letter.
For the PDB that is `entity_poly.pdbx_seq_one_letter_code_can`, not `pdbx_seq_one_letter_code`, whose parenthesized residues such as `(MSE)` are rejected by rule 4.
The adapter for each source names its field in its decision record.

A record whose sequence is rejected has no sequence digest under this document.
A writer MUST NOT store a substitute value for it.

Vectors: `seq-canonical`, `seq-lowercase-accepted`, `seq-ascii-whitespace-removed`, `seq-unknown-residue-x`, `seq-nucleotide`, `seq-parenthesized-residue-rejected`, `seq-non-ascii-letter-rejected`, `seq-fullwidth-letter-rejected`, `seq-no-break-space-rejected`, `seq-stop-symbol-rejected`, `seq-gap-rejected`, `seq-digit-rejected`, `seq-empty-rejected`, `seq-whitespace-only-rejected`.

### 7.2 The Join Key

Two records hold the same sequence when they agree on the pair (`molecule_type`, `sequence_sha256`): the value of the column named by `molecule_type_column` and the value of the `sequence.digest` column.
The digest alone is not a key.
The DNA strand `ACGT` and the peptide `ACGT` have one digest and two join keys.

`molecule_type` is one of `protein`, `dna`, `rna`, `na_hybrid`, `other`.

Exact identity of sequences understates how related two records are: a construct and its reference sequence usually differ in length.
A report that joins on this key MUST NOT describe a missing match as evidence that two sequences are unrelated.

Vectors: `seq-join-key-acgt-dna`, `seq-join-key-acgt-protein`.

### 7.3 Sequence Record Sets

A record set whose schema has a field with the role `sequence.digest` is a **sequence record set**.
Every sequence record set has the same core columns, so that a sequence source added later is another adapter and not a new kind of data.
The names are the plan's, as later amended.
A schema that has a `sequence.digest` field and departs from this table is rejected with `schema.role_rule`.

| Column | Type | Nullable | Hashed | Role and attributes |
| --- | --- | --- | --- | --- |
| `sequence` | `string` | no | yes | `sequence.protein`, `sequence.nucleotide`, or `sequence.polymer` |
| `sequence_sha256` | `string` | no | yes | `sequence.digest`, with `digest_of: "sequence"` and `molecule_type_column: "molecule_type"` |
| `length` | `int` | no | no | none |
| `molecule_type` | `string` | no | yes | none |
| `taxon_ids` | `list<int>` | yes | yes | `taxon` |

1. `sequence` holds the source's canonical one-letter sequence exactly as received (section 3.3).
   It is not replaced by its normalized form.
2. `sequence_sha256` is the sequence digest of `sequence` (section 7.1).
   It is the only `sequence.digest` field of the record set.
3. `length` is the number of letters of the sequence, which is the number of bytes that section 7.1 hashes.
   Provsnap computes it, so it is unhashed (section 3.4).
   A record whose `length` is another number is rejected with `record.invalid_value`.
4. `molecule_type` is one of the five values of section 7.2.
5. `taxon_ids` holds the NCBI Taxonomy IDs of the source organisms, sorted in ascending order with no repeats.
   It is null when the source states no organism.
6. Columns that belong to one source sit beside these.
   `_id`, `_public_on`, and `_public_precision` are present as in every record set.

Vectors: `schema-sequence-*`, `rec-sequence-length-mismatch-rejected`.

## 8. Artifacts

### 8.1 `raw_sha256`

`raw_sha256 = digest(the artifact's bytes exactly as served)`.
It identifies a blob in the store and a row of the retrieval manifest.
It never appears in `content`, because an upstream recompression changes it without changing the data.

### 8.2 `content_sha256`

`content_sha256 = digest(C)`, where `C` is determined by the artifact's bytes `B` alone:

1. If `B` is at least two bytes long and starts with the bytes `0x1F 0x8B`, `B` is a gzip file.
   `C` is the result of decoding it under section 8.3.
2. Otherwise, `C = B`, and `content_sha256` equals `raw_sha256`.

Exactly one layer of gzip is removed.
If `C` itself starts with `0x1F 0x8B`, it is not decoded again.
For a `.tar.gz` release file, `C` is the tar stream; members of the tar are not hashed one by one.

The definition is over the whole byte string.
An implementation may compute it over a stream of chunks, provided the result is the same and nothing is reported before the last byte has been checked.

Vectors: `art-uncompressed`, `art-gzip-single-member`, `art-gzip-repacked`, `art-gzip-multi-member`, `art-gzip-deflated`, `art-gzip-empty-member`, `art-gzip-with-empty-member-between`, `art-gzip-one-layer-only`, `art-empty-file`, `art-one-byte-1f`, `art-lock-example-release-file`.

### 8.3 Decoding Gzip

A gzip file (RFC 1952) is a series of one or more members.
`C` is the concatenation of the decoded data of every member, in order.
Decoding fails closed: any failure below rejects the artifact with `artifact.gzip_invalid`, and no partial output is ever hashed.

For each member, in order:

1. **Header.**
   The member starts with `0x1F 0x8B`.
   The compression method byte MUST be 8 (DEFLATE).
   The three reserved bits of the flag byte (0x20, 0x40, 0x80) MUST be zero.
   The optional fields are skipped as RFC 1952 lays them out: the extra field (flag 0x04), the filename (0x08), and the comment (0x10).
   If the header checksum is present (flag 0x02), it MUST equal the low 16 bits of the CRC32 of all header bytes before it.
   The modification time, the extra-flags byte, the operating-system byte, and the text flag (0x01) are ignored.
2. **Data.**
   The DEFLATE stream (RFC 1951) MUST decode completely, up to and including its final block.
3. **Trailer.**
   The next eight bytes MUST be the CRC32 of the member's decoded data and its length modulo 2^32, both least significant byte first, and both MUST match.

After a member:

4. If no byte remains, decoding ends.
5. If the first remaining byte is not `0x1F`, or a second byte remains and is not `0x8B`, the remainder is trailing data and the artifact is rejected.
   Zero padding is trailing data.
6. Otherwise, the remainder MUST be a complete member, decoded by rules 1 to 3.

An input that ends inside a header, a DEFLATE stream, or a trailer is truncated and is rejected.
A member whose decoded data is empty is valid.

Decoders in common use disagree on files with several members, with trailing bytes, and on truncation.
An implementation MUST NOT rely on a library's default behavior without checking it against the vectors.

Vectors: `art-gzip-truncated-rejected`, `art-gzip-truncated-in-data-rejected`, `art-gzip-truncated-header-rejected`, `art-gzip-truncated-second-member-rejected`, `art-gzip-trailing-junk-rejected`, `art-gzip-zero-padding-rejected`, `art-gzip-crc-mismatch-rejected`, `art-gzip-size-mismatch-rejected`, `art-gzip-header-crc-mismatch-rejected`, `art-gzip-reserved-flag-rejected`, `art-gzip-unknown-method-rejected`.

### 8.4 Pinned and Observed Artifacts

An adapter classes each artifact it fetches.

- **Pinned:** upstream addresses those exact bytes durably.
  Examples: a numbered release file; a file of the wwPDB versioned archive.
- **Observed:** everything else.
  Examples: an API response; a directory listing; a holdings file; a bulk file that upstream rewrites in place or deletes after a retention period.

The class decides where an artifact may appear:

1. Only pinned artifacts appear in `content`, and only by `content_sha256` (section 9.6).
2. An observed artifact appears in no digest of the lock.
   What was retrieved, from where, and when goes to the retrieval manifest, a file in the snapshot directory, and `context` records that file's name, row count, and SHA-256 (section 9.11).
   Observed bytes stay trustworthy without being hashed into the ID, because the data root authenticates the records parsed from them.
3. A record set that depends on an observed artifact says so with `"inputs": "observed"` (section 9.7).

## 9. The Lock Document

A lock is one JSON document.
This section defines every member.
Unless a member is described as nullable, `null` is not allowed.
Every object has exactly the members listed for it: a missing member and an unknown member are both rejected with `lock.invalid_structure`, as is any other breach of this section.
One kind of breach has a condition of its own: a lock that breaks a filename rule of section 9.6 is rejected with `lock.unsafe_name`.

### 9.1 Top Level and General Rules

| Member | Type | Constraint |
| --- | --- | --- |
| `lock_version` | integer | `1`. |
| `snapshot_id` | digest string | Equal to `digest(JCS(content))` (section 10.1). |
| `licensing_id` | digest string | Equal to `digest(JCS(licensing))` (section 10.2). |
| `content` | object | Section 9.2. Everything that defines the dataset. |
| `licensing` | object | Section 9.9. The license assessment of the dataset. |
| `context` | object | Section 9.11. What differs between rebuilds. Covered by neither ID. |

General rules for the whole document:

1. **Value types.**
   A lock holds only objects, arrays, strings, integers, booleans, and `null`.
   Every number is an integer from 0 to 2^53 - 1.
   No member holds a fraction, an exponent, or a negative number (section 13.1 enforces this on the text).
2. **Keys.**
   Every object key is a nonempty string of printable ASCII characters (`U+0020` to `U+007E`).
3. **Sorted arrays.**
   Every array in `content`, `licensing`, and `context` is sorted by a key that this document names, and a reader rejects one that is out of order.
   "Sorted" means strictly ascending in byte order by the stated key, which also forbids duplicates.
   Section 9.6 says how two elements of `artifacts` with one `source` and one `name` are rejected.
   An array inside the `options` of a source or the `params` of a transform follows the same rule: an array of strings is sorted in the byte order of its UTF-8 form, and an array of integers is sorted by value.
   An array of objects is sorted by a key that the specification of the adapter or of the transform names.
   No other array is allowed there: no array of arrays, of booleans, or of nulls, and no mix of kinds.
   A list whose order has meaning is written as an array of objects that carry their position as a member.
   A reader checks the order of every array of strings and of integers.
   It checks the order of an array of objects only where it knows the definition.
4. **Purity of `content`.**
   `content` MUST NOT hold a run time, a URL, a host, a filepath, a tool version, a batch size, or any value derived from the clock.
   Dates that the recipe states, such as `as_of` and window bounds, are data and belong there.
5. **File form (informative).**
   The IDs are computed over parsed values, so whitespace, member order, and escape style in the file do not affect them.
   A writer SHOULD write UTF-8 with two-space indentation, the member order of this section, characters outside ASCII as themselves, and a final linefeed.

### 9.2 `content`

| Member | Type | Constraint |
| --- | --- | --- |
| `name` | string | The recipe's name. Matches `^[a-z0-9][a-z0-9._-]{0,63}$`. |
| `version` | string | The recipe's version, as written. Matches `^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$`. |
| `parents` | array of digest strings | The snapshot IDs of the locks this lock was derived from. Sorted. Empty for a lock made from a recipe. |
| `sources` | array of objects | Section 9.3. Sorted by `id`. Empty exactly when `parents` is not empty. |
| `artifacts` | array of objects | Section 9.6. Sorted by `source`, then `name`; section 9.6 says which rule two elements with one `source` and one `name` break. Empty when `parents` is not empty. |
| `record_sets` | array of objects | Section 9.7. Sorted by `name`. |

For a lock made from a recipe, `record_sets` has exactly one entry for each record set that a source's selection requests: the names are `<source id>.<short name>` for each `id` in `sources` and each short name in that source's `select.record_sets`.
A requested record set with no records still has an entry, and there is no other entry.

### 9.3 Sources and Pins

Each element of `sources`:

| Member | Type | Constraint |
| --- | --- | --- |
| `id` | string | The adapter ID. Matches `^[a-z][a-z0-9_]{0,31}$`. Unique within the lock. |
| `pin` | object | Below. |
| `select` | object | Section 9.4. |

The `pin` object always has three members.

| Member | Type | Constraint |
| --- | --- | --- |
| `kind` | string | `as_of`, `release`, or `rolling`. |
| `as_of` | date string or null | The recipe's as-of date for `kind: as_of`; otherwise null. |
| `release` | string or null | The release the source was read at. Never null for `kind: as_of` and `kind: release`; always null for `kind: rolling`. Matches `^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$`. |

- `as_of`: the recipe states a date.
  `as_of` records that date and `release` records the release it resolved to (section 11.3).
- `release`: the recipe names a release.
  `as_of` is null.
- `rolling`: the source has no releases and the recipe states neither.
  Both are null.
  When the source was read is recorded in `context`, never here.

### 9.4 `select`

The `select` object always has five members.

| Member | Type | Constraint |
| --- | --- | --- |
| `ids` | array of strings, or null | The requested IDs in the source's canonical form (section 11.2). Sorted. Each is 1 to 255 printable ASCII characters with no space. Null when the recipe gives no ID list, and never an empty array. |
| `missing` | array of objects | IDs that were requested, or discovered, and are not selected. Sorted by `id`. |
| `record_sets` | array of strings | The short names of the record sets requested from this source. Sorted. Not empty. Each matches `^[a-z][a-z0-9_]{0,63}$`. |
| `window` | object or null | Section 9.5. Null when the recipe states no date window. |
| `options` | object | Members that belong to one adapter (section 9.12). |

Each element of `missing` has two members: `id`, in the same canonical form as `ids`, and `reason`, one of:

| Reason | Meaning |
| --- | --- |
| `removed` | The record was public at the pinned state, or at an earlier time, and upstream no longer serves it. Examples: an obsoleted PDB entry; a withdrawn PubChem CID. |
| `not_found` | Upstream has no public record with this ID, and nothing shows that it ever had. |
| `after_pin` | The record exists upstream but entered the source after the pinned state. |
| `outside_window` | Upstream returned the record, and its public date does not pass the selection window (section 12.3): the outcome is `outside`, `imprecise`, or `undated`. |
| `excluded_source` | Upstream returned the assay, and the source filter of the selection does not pass it. It is used only in the `missing` list of the bioactivity part of a `pubchem` selection (section 9.12), and never in `select.missing`. |

1. When `ids` is not null, every `missing` ID MUST be a member of `ids`, and every member of `ids` MUST be accounted for: it is the ID of a selected unit, or it is a `missing` ID.
2. When `ids` is null, the selection names no unit in `ids`: it discovers its units, by a window or a query, or it selects through a part of its own (rule 7).
   The discovered IDs are not listed in `select`: they are the `_id` values of the source's record sets.
   `missing` then lists IDs that the selection discovered and could not fetch, such as an entry that was public at `as_of` and has been removed since.
   `outside_window` is not used when `ids` is null.
3. A writer MUST reconcile every requested ID against what upstream returned.
   An ID that upstream silently omitted is `missing`; it is never dropped without a trace.
   An ID that an otherwise successful answer leaves out, with no other evidence about it, has the reason `not_found`.
   A request that fails is not an answer: it is an upstream failure, and no lock is written.
4. The reasons `removed`, `not_found`, and `after_pin` say what upstream answered, and take precedence.
   `outside_window` applies only to an ID that upstream returned, and only in a selection that has a window.
5. When `ids` and `window` are both not null, the number of `outside_window` entries is at least `excluded.imprecise + excluded.undated`, because each such unit is one requested ID.
   A reader checks this, and checks the two conditions of rule 4.
6. `ids` is null or holds at least one ID.
   A recipe cannot state an empty ID list (section 11.2), so no writer produces an empty array, and a reader rejects one.
7. A selection can request or discover IDs of a second kind, which `ids` does not hold.
   A `pubchem` selection requests assays by their own IDs, and its whole-heading part discovers the compounds that its annotations link (section 9.12).
   Each such part accounts for its IDs in a `missing` list of its own, inside `options`, and never in `select.missing`.
   One list cannot hold IDs of two kinds: compound 1000 and assay 1000 would be one entry.
   Each element of a part's list has the members `id` and `reason` of this section, with the ID in the canonical form of its own kind, and the list is sorted by `id`.
   Rules 3 and 4 hold for it as they hold for `select.missing`: a writer reconciles every ID that the part requested or discovered against what upstream returned.
   Section 9.12 says which reasons each list uses.
   `select.missing` of such a selection holds IDs of the kind of `ids` only.
   Rule 1 holds for it unchanged when `ids` is not null, and it is empty when `ids` is null.
   Two lists of one selection can hold IDs of one kind, as `select.missing` and `headings.missing` of a `pubchem` selection both hold compound IDs.
   An ID that two such lists hold has the same reason in both, because upstream gave one answer about it, and a reader checks this.
   Lists of two kinds are never compared.

Vectors: `select-accounting-*`.

### 9.5 The Window

| Member | Type | Constraint |
| --- | --- | --- |
| `role` | string | `date.public`. No other role is defined in lock version 1. |
| `since` | date string or null | The inclusive lower bound. |
| `before` | date string or null | The exclusive upper bound. |
| `closed` | boolean or null | Whether the window can gain members later (section 12.4). |
| `excluded` | object | Two counts: `imprecise` and `undated`. |

1. At least one of `since` and `before` is not null.
   If both are given, `since` is earlier than `before`.
2. The window applies to the source's **selection units**: the entities that `ids` names, that the window discovers, or that a query returns as rows.
   A unit passes when its public date fits the window (section 12.3).
   Records of a unit that passes are selected in every requested record set, whatever their own `_public_on`.
   For example, the polymer entities of a PDB entry follow the entry.
   The units of a `pubchem` selection are its named compounds, and its other parts are not tested (section 9.12).
3. `excluded.undated` counts the candidate units with no public date.
   `excluded.imprecise` counts the candidate units whose date interval overlaps the window without fitting inside it.
   A unit whose interval lies wholly outside the window is counted in neither.
   The candidates are the units the selection would hold if the window were absent.
   For a source with several queries, the counts are sums over its queries.
   For a source whose public dates all have `day` precision and are never null, both counts are 0.
   When the selection has an ID list, each excluded unit is also listed in `missing` with the reason `outside_window` (section 9.4).
4. `closed` is null unless the pin's `kind` is `as_of`.
   For an `as_of` pin it is null or the value section 12.4 defines.

### 9.6 Artifacts

Each element of `artifacts` is one pinned artifact.

| Member | Type | Constraint |
| --- | --- | --- |
| `source` | string | The `id` of a source of this lock. |
| `name` | string | The last segment of the path under which upstream publishes the file. That says what the name means, and it is no rule that a reader checks. A filename, as defined below. Unique within its source, also when letter case is ignored. |
| `content_sha256` | digest string | Section 8.2. |

A **filename** is 1 to 255 printable ASCII characters, with no space, `/`, or backslash, and it is neither `.` nor `..`.
Those two name a directory and its parent, so neither can be the name of a file, and a path that is built from one leaves the directory that was meant.
Every other string of that form is a filename, and so `.hidden`, which starts with a full stop, and `...` are filenames.

No two artifacts of one source have names that are equal after ASCII lowercasing (section 2.5).
So two artifacts of one source never have one name, and never two names that differ only in letter case.
`A.gz` and `a.gz` are two names in a lock and one file on a filesystem that ignores letter case.
Artifacts of two sources may have such names.
No name is folded: names are recorded as upstream publishes them, and `artifacts` is sorted by their bytes (section 9.2).

The definition of a filename and the rule on the names of one source are the **filename rules**.
A lock that breaks one of them is rejected with `lock.unsafe_name`, and not with `lock.invalid_structure`.
That holds for the `name` of an artifact, and for the `name` of the retrieval manifest (section 9.11), when it is a string and not a filename.
Such a string holds a `/`, a backslash, a space, a control character, or a character outside ASCII, or it is empty, longer than 255 characters, `.`, or `..`.
It holds as well for two artifacts of one source whose names are equal after ASCII lowercasing.
A `name` that is not a string is a value of the wrong type, and is rejected with `lock.invalid_structure`, like every other breach of section 9.

A reader checks the filename rules in step 6 of section 13.1, after both ID checks and after every other rule of section 9.
So a lock that breaks a filename rule and another rule of section 9 as well is rejected with `lock.invalid_structure`.
The order of `artifacts` is one of the other rules: no element sorts before the one in front of it.
Two elements with one `source` and one `name` break the filename rules, and not that order.
No ID covers the name of the retrieval manifest, and step 6 is where a reader checks it.
A reader stops at the first failure, so no name that breaks a filename rule is used to build a path.

`artifacts` lists exactly the pinned artifacts that some record set names as an input: every element is referenced by at least one `derived_from` entry of kind `artifact`, and every such entry refers to an element (section 9.8).

An artifact is an **input** of a record set when the transform reads column values out of its bytes.
A file that a record set only **describes** is not an input.
Each record of such a record set stands for one file and holds that file's `content_sha256` in a column with the role `structure.file`, and no column value is read from the file's bytes.
A described file MUST NOT appear in `derived_from` or in `artifacts`, whether it is pinned or observed.
It is pinned by its record, and so by the data root.
The `files` record set of `rcsb` describes its files in this way: its `derived_from` is empty, and its `inputs` is `observed`, because the list of files comes from observed listings.

Vectors: `lock-filename-*`.

### 9.7 Record Sets

Each element of `record_sets`:

| Member | Type | Constraint |
| --- | --- | --- |
| `name` | string | `<source id>.<short name>`. Matches `^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}$`. Unique within the lock. |
| `tier` | string | `exact`, `membership`, `dated`, or `forward`. |
| `records` | integer | The number of records, which is the number of leaves of both roots. |
| `schema_sha256` | digest string | Section 5.5. |
| `root_sha256` | digest string | Section 6.3. |
| `inputs` | string | `listed` or `observed` (section 9.8). |
| `derived_from` | array of objects | Typed references to the inputs (section 9.8). |
| `transform` | object | Section 9.8. |
| `recompute` | string | `exact` or `pinned` (section 9.8). |
| `excluded` | object or null | The counts `imprecise` and `undated` when `transform.id` is `provsnap.window`; null otherwise (section 9.8). |

The **tier** belongs to the record set, not to the source.
It says what upstream alone lets a later rebuild prove.

| Tier | Meaning |
| --- | --- |
| `exact` | Upstream archives the inputs, or the versioned records that the selection pins, under a stable name. A rebuild from upstream MUST reproduce the data root; a difference is an integrity failure. |
| `membership` | The set of records at the pin is reconstructible, and file content is pinned to a major version. A difference from upstream is drift. |
| `dated` | The inputs carry a date, but upstream serves only the newest. A rebuild needs bytes that were kept. A difference from upstream is drift. |
| `forward` | The inputs are current-only. The lock detects drift and cannot rebuild the past from upstream. |

Whatever the tier, a difference between the lock and bytes from a local store or a bundle is an integrity failure.
The tier changes no digest.
A writer does not choose a tier.
For a record set made from a recipe, the adapter's decision record fixes how the tier follows from the normalized selection and from the ID and the version of the transform.
So one recipe and one upstream state give one tier (section 14).
A record set of a derived lock has the weakest tier among its input record sets, in the order `exact`, `membership`, `dated`, `forward`.

### 9.8 The Derivation Record

Four members of a record-set entry say what the record set was made from, by what, and how far it can be made again.

**`inputs` and `derived_from`.**
`derived_from` is an array of typed references, sorted by `kind`, then `digest`.
Each has two members:

| `kind` | `digest` is |
| --- | --- |
| `artifact` | The `content_sha256` of a pinned artifact. It MUST be listed in `content.artifacts`. |
| `record_set` | The data root (`root_sha256`) of an input record set. When that record set belongs to another lock, that lock's snapshot ID MUST be in `content.parents`. So in a lock with no parent, the reference is the data root of another record set of the same lock. |
| `license_map` | The license root (`license_root_sha256`) of an input record set, as assessed when this record set was derived. |

- `"inputs": "listed"`: `derived_from` names every input, and is not empty.
- `"inputs": "observed"`: at least one input is an observed artifact (section 8.4), which the retrieval manifest lists.
  `derived_from` is empty.
  A record set that has both observed and pinned inputs is `observed`, and its pinned inputs are then recorded only in the retrieval manifest.

A bare digest in place of a typed reference is invalid.

A reader checks what a bare lock shows.
When `content.parents` is empty, every reference of kind `record_set` MUST equal the `root_sha256` of another entry of `content.record_sets` in the same lock; an entry does not count for itself.
A lock that breaks this is rejected with `lock.invalid_structure`.
When the lock has a parent, the reference may name a record set of the parent, which a bare lock does not show, and a reader does not check it.

**`transform`.**

| Member | Type | Constraint |
| --- | --- | --- |
| `id` | string | Dotted lowercase names: `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`, at most 128 characters. |
| `version` | integer | At least 1. It increases whenever the transform can produce a different record for the same input. |
| `params` | object | The transform's parameters, as a closed shape per transform and version. Values follow the general rules of section 9.1; a decimal parameter is written as a string. An array that is a set is sorted. |
| `seed` | integer or null | The random seed, when the transform uses one. |
| `tools` | array of objects | Outside programs the transform ran, each with `name` and `version` (1 to 255 printable ASCII characters with no space). Sorted by `name`, then `version`. Empty in provsnap 0.1. |

A reader that meets a transform `id` or `version` it does not implement MUST NOT guess its meaning.
It can still verify stored tables against their roots.
It MUST refuse to re-derive, and SHOULD name the tool release recorded in `context.tool`.

**`recompute`.**

- `exact`: the same inputs give the same data root on any machine.
  If verified inputs give another root, that is an integrity failure, and the report names the transform.
- `pinned`: the output is recorded by its root, but an outside tool may not reproduce it bit for bit.
  A rebuild reports whether it reproduced and keeps the stored table as the reference.

**Derived locks.**
A derived lock has at least one snapshot ID in `content.parents`, an empty `sources`, and an empty `artifacts`.
Each of its record sets has `"inputs": "listed"` and at least one reference of kind `record_set`.
It cannot be rebuilt without its parent locks.

1. **Record sets.**
   A lock derived by one of the two transforms below has exactly one parent.
   It has one record set for each derived record set of the parent, with the same `name`, and every one of them has the same `transform` object.
   By default it derives all record sets of the parent, or else a nonempty subset chosen by the caller.
   A record set that becomes empty stays, with `records: 0`.
   For any other transform, its own specification says which record sets the derived lock has.
2. **Licenses.**
   A derivation does not assess licenses.
   Each record of a derived lock keeps the `_license` and the `_license_rule` of the parent record it came from, and the `licensing.registry` of the derived lock equals the parent's.
   The license roots, the counts, and the verdict are computed over the records that remain.
   A transform may assess licenses again only if its specification says so, and neither transform below does.
   To assess the same data under another registry, a new lock is written with the parent's `content` and a new `licensing`.
   It has the same `snapshot_id` and another `licensing_id` (section 10.3).
   No lock is rewritten (section 13.3).
3. **Name and version.**
   With one parent, `content.name` and `content.version` are the parent's, unless the caller states others.
   With two or more parents there is no default: the caller MUST state both.

**The two derivation transforms of provsnap 0.1.**
Both keep the input's `name`, `schema_sha256`, and tier, and both are `recompute: exact` with `version: 1`, `seed: null`, and `tools: []`.

| `transform.id` | `params` | Output | `derived_from` |
| --- | --- | --- | --- |
| `provsnap.window` | `{"role": "date.public", "since": <date or null>, "before": <date or null>}`, a valid window (section 12.3) | The records of the input whose own public date fits the window. The entry's `excluded` holds the counts of input records that were `imprecise` and `undated` (section 12.3). | One reference of kind `record_set`: the input's data root. |
| `provsnap.license_filter` | `{"licenses": [<license ID>, ...]}`, sorted and not empty | The records of the input whose `_license` is in the list. | Two references: kind `license_map` with the input's license root, and kind `record_set` with the input's data root. |

This table defines version 1 of each transform.
A reader checks every entry whose `transform.id` is one of these two and whose `version` is 1 against it: the exact shape of `params`, the kinds in `derived_from`, `inputs`, `recompute`, `seed`, and `tools`.
Another version of either transform is an unknown transform (section 13.2).
A reader also checks rule 1 above for a lock that uses version 1 of either transform.
Whatever the version, `excluded` is an object exactly when `transform.id` is `provsnap.window`.

`provsnap.window` tests each record's own `_public_on` and `_public_precision`.
A record with `unknown` precision never passes it.
This differs from a selection window (section 9.5), which tests selection units.

Vectors: `lock-derived-window`, `lock-derived-license-filter`, `lock-record-set-reference-within-lock`.

### 9.9 `licensing`

| Member | Type | Constraint |
| --- | --- | --- |
| `registry` | object | `version`: the registry's own version string, matching `^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$`. `sha256`: the digest string of the registry file's bytes as the engine loaded them. |
| `record_sets` | array of objects | One element for each element of `content.record_sets`, with the same names in the same order. |
| `verdict` | object | Section 9.10. |

Each element of `licensing.record_sets`:

| Member | Type | Constraint |
| --- | --- | --- |
| `name` | string | The record set's name. |
| `license_root_sha256` | digest string | Section 6.4. |
| `licenses` | object | Maps each license ID that occurs in the record set to the number of records that carry it. |

1. A **license ID** is an SPDX license identifier or a `LicenseRef-` identifier.
   It matches `^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$`.
   A record carries exactly one license ID; license expressions are not used.
2. `licenses` lists a license only when at least one record carries it.
   Every count is at least 1, and the counts sum to the record set's `records`.
   For an empty record set it is `{}`.
3. Two license IDs are reserved.
   `LicenseRef-provsnap-unverified` marks a record that no registry rule matched.
   `LicenseRef-provsnap-conflict` marks a record that matched rules with different licenses.

Rules 4 to 10 fix the license that the rules of a registry give a record.
They are part of this document because `_license` enters the license root.
The registry's file format is not (section 1.1).

4. **Comparing license IDs.**
   License IDs are compared as bytes, with two exceptions.
   Both use ASCII lowercasing (section 2.5) and no Unicode case mapping, as SPDX compares its identifiers.
    - The two reserved IDs of rule 3 are recognized in any letter case: `licenseref-provsnap-unverified` is reserved.
      Every rule of this document that names a reserved ID applies to such an ID.
    - A registry MUST NOT hold two license IDs that are equal after ASCII lowercasing.
      An engine rejects such a registry when it loads it, with `registry.invalid`.

    In every other respect an ID that differs from a registry's ID only in letter case is another ID: it is absent from the registry, and so it is unverified (section 9.10).

5. **Rules.**
   A rule belongs to one record set.
   It has an ID, one license ID, and one expected value for each **key column** that the registry declares for that record set.
   An expected value is a string or null.
   A rule has no pattern, no wildcard, and no default.
   A record set may declare no key column; it then has at most one rule, which matches every key.
   A rule that breaks this form is malformed, and an engine rejects the registry that holds it, with `registry.invalid`.
   A rule is malformed when it lacks a value for a key column, gives a value for a column that is not a key column, or gives a value that is neither a string nor null.
   It is also malformed when it names a license that is not a license ID, or shares its ID with another rule.
6. **Keys.**
   The adapter gives each record its **keys**: one for each statement of terms that the record rests on, such as each reference that an annotation cites.
   A key holds a string or null for every key column.
   The adapter's decision record says where the keys come from.
   A key is an object.
   A key of another JSON type, such as an array, a string, or null, holds none of the key columns: it is rejected with `record.column_mismatch`, as a line of the record carrier that is not an object is (section 3.5).
   A key that lacks a key column, or holds a column that is not one, has the same condition.
   A key value that is neither a string nor null is rejected with `canonical.type_mismatch`.
   A key comes from an adapter and not from the user, so for an adapter that provsnap ships either one is a defect in provsnap (section 1.6 rule 2).
7. **Matching.**
   A rule matches a key when the two agree in every key column: both values are null, or both are strings that are equal after trimming.
   **Trimming** removes, from both ends of a string, every character that is one of the six ASCII whitespace characters of section 7.1: `U+0020`, `U+0009`, `U+000A`, `U+000D`, `U+000C`, and `U+000B`.
   It removes nothing else: not `U+00A0`, not any other space that only Unicode defines, and nothing inside the string.
   Letter case is not folded.
   Null is not the empty string: a null in a key matches only a null in a rule.
   A rule that agrees with a key in some key columns and not in all of them does not match it.
8. **Assignment.**
   When the rules that match a record's keys name two or more different license IDs, the record gets `LicenseRef-provsnap-conflict`.
   Otherwise, when any of its keys matches no rule, it gets `LicenseRef-provsnap-unverified`; so does a record with no key, and every record of a record set that has no rule.
   Otherwise, every key matched, all the matched rules name one license ID, and the record gets it.
   A match of some keys, or of some key columns, never gives a verified license.
9. **Overlap.**
   A registry MUST NOT hold two rules of one record set that can match the same key.
   For this test the values are compared after trimming, and null, the empty string, and a string of nothing but whitespace count as one value.
   So two rules that differ only in that one expects null where the other expects `""` or whitespace overlap, although rule 7 keeps null and the empty string apart.
   This is the conservative reading.
   Overlap is an error whatever licenses the two rules name.
   An engine rejects such a registry when it loads it, with `registry.invalid`.
10. **Citations.**
    Every rule carries `statement_url`, the address of the provider's statement that the rule rests on, and `checked_on`, the date on which someone last read that statement; the design of the license engine requires both.
    Both are required: an engine rejects a registry in which a rule lacks either, with `registry.invalid`.
    The spelling and the grammar of the two members belong to the registry's file format.
    That format is not specified in this document, and no other document specifies it yet (section 15, entry 109); the plan's "Registry" section shows the intended TOML form.
    This rule therefore has no vector.
    Where a registry is a TOML file, its text is read by step (a) of section 11.1 rule 7: as TOML 1.0.0, with the same four limits and the same readings, so that a registry loads alike under every interpreter and every setting of one.
    A registry whose text fails that step is rejected with `registry.invalid`, and an implementation does not fail in another way.
    The `toml-*` vectors of section 11.1 test the step.

Vectors: `license-assign-*`, `registry-*`.
In those vectors a rule has only the members that decide the license.

### 9.10 The Verdict

The verdict states what may be done with the whole set when it is redistributed as one merged dataset.
It is a function of the set `S` of distinct license IDs across all record sets of the lock, and of the registry.
It does not depend on record counts or on order.

| Member | Type | Constraint |
| --- | --- | --- |
| `verdict` | string | `ok`, `ok-with-obligations`, or `blocked`. |
| `commercial_use` | string | `allowed`, `forbidden`, or `unknown`. |
| `share_alike` | string | `required`, `not_required`, or `unknown`. |
| `reason_codes` | array of strings | Sorted. The codes below that hold. |

The registry gives each license four facts, each with three states and no default: `redistribution` and `commercial_use` (`allowed`, `forbidden`, `unknown`), and `share_alike` and `attribution` (`required`, `not_required`, `unknown`).
A license in `S` is **unverified** when it is one of the two reserved IDs, in any letter case (section 9.9 rule 4), or is absent from the registry.
The facts that a registry gives a reserved ID are never used.
Every other license in `S` is verified.
`redistribution` and `commercial_use` are permissions.
`share_alike` and `attribution` are obligations, which is why their states are named `required` and `not_required`; like every fact they have the third state `unknown` and no default.

| Reason code | Holds when | Class |
| --- | --- | --- |
| `unverified` | `S` has an unverified license. | blocking |
| `redistribution_forbidden` | A verified license has `redistribution: forbidden`. | blocking |
| `redistribution_unknown` | A verified license has `redistribution: unknown`. | blocking |
| `share_alike_unknown` | A verified license has `share_alike: unknown`. | blocking |
| `share_alike_conflict` | Two different verified licenses both have `share_alike: required`, and the registry does not declare the pair compatible. A pair is unordered. | blocking |
| `share_alike_with_non_commercial` | A verified license has `share_alike: required`, and a different verified license has `commercial_use: forbidden`. | blocking |
| `commercial_use_forbidden` | A verified license has `commercial_use: forbidden`. | obligation |
| `commercial_use_unknown` | A verified license has `commercial_use: unknown`. | obligation |
| `share_alike_required` | A verified license has `share_alike: required`. | obligation |
| `attribution_required` | A verified license has `attribution: required`. | obligation |
| `attribution_unknown` | A verified license has `attribution: unknown`. | obligation |

1. `verdict` is `blocked` when any blocking code holds; otherwise `ok-with-obligations` when any obligation code holds; otherwise `ok`.
2. `commercial_use` is `forbidden` when a verified license forbids it; otherwise `unknown` when `S` has an unverified license or a verified license with `commercial_use: unknown`; otherwise `allowed`.
3. `share_alike` is `required` when a verified license requires it; otherwise `unknown` when `S` has an unverified license or a verified license with `share_alike: unknown`; otherwise `not_required`.
4. Every code is a condition that stays true when a license is added to `S`.
   The verdict is therefore monotone: adding a license never makes it more permissive.
   An unknown fact never reads as permission.
5. A reader checks the verdict against its own reason codes.
   `verdict` follows rule 1.
   `commercial_use` is `forbidden` exactly when `commercial_use_forbidden` is present; otherwise `unknown` exactly when `unverified` or `commercial_use_unknown` is present; otherwise `allowed`.
   `share_alike` is `required` exactly when `share_alike_required` is present; otherwise `unknown` exactly when `unverified` or `share_alike_unknown` is present; otherwise `not_required`.
   `share_alike_conflict` requires `share_alike_required`, and `share_alike_with_non_commercial` requires both `share_alike_required` and `commercial_use_forbidden`.
   A reader also checks the verdict against the license IDs that the lock lists.
   When any `licenses` object of `licensing.record_sets` has a reserved ID among its keys, in any letter case, `reason_codes` MUST include `unverified`.
   Such a lock is therefore `blocked`, and it is never `ok`.
   A lock that lists a reserved ID and lacks that code is rejected with `lock.invalid_structure`.
   A reserved ID is unverified under every registry, so a reader needs no registry for this check.
   Beyond it, a reader cannot check which codes hold without the registry.
6. Lock version 1 has **one mode**: redistribution of the whole set as one merged dataset.
   The verdict of this section is the verdict for that mode, and a lock stores no other.
   The design makes the verdict a function of the license set and of "the requested mode"; with one mode, the mode is not an input.
   A verdict for another purpose, such as internal use, is not part of lock version 1: provsnap MUST NOT store one in a version 1 lock, and MUST NOT present one in place of this verdict.

This is the conservative reading: a merged table that holds share-alike records is treated as an adaptation.
Counsel has not reviewed it, and provsnap reports license facts and gives no legal advice.

Vectors: `verdict-empty`, `verdict-cc0`, `verdict-attribution`, `verdict-lock-example`, `verdict-non-commercial`, `verdict-share-alike-with-non-commercial`, `verdict-single-nc-sa-license`, `verdict-two-share-alike`, `verdict-two-share-alike-declared-compatible`, `verdict-unverified`, `verdict-not-in-registry`, `verdict-reserved-id-in-another-case`, `verdict-redistribution-forbidden`, `verdict-unknown-facts`.
The license facts in these vectors are test inputs, not statements about real licenses.

### 9.11 `context`

`context` holds what differs between two rebuilds of the same dataset.
No digest in the lock covers it.
A reader MUST NOT fetch a URL, open a path, or run anything named in `context`.

| Member | Type | Constraint |
| --- | --- | --- |
| `created_at` | timestamp string | When the lock was written. |
| `tool` | object | `name` and `version` of the program that wrote the lock. |
| `adapters` | array of objects | One per adapter that ran: `id`, which is a source ID and matches the pattern of section 9.3, and the `distribution` and `version` of the installed package that supplied it. Sorted by `id`. |
| `environment` | object | `python`, `pyarrow`, `sqlite`, and `platform`, each a string. |
| `retrieval_manifest` | object or null | `name` (a filename as section 9.6 defines it, so neither `.` nor `..`), `rows` (an integer), and `sha256` (the digest string of the file's bytes). Null when the run fetched nothing, as for a derived lock. |
| `retrievals` | array of objects | One per source that was read: `source`, which is a source ID and matches the pattern of section 9.3, and `started_at`, `finished_at`, and `upstream_state`. Sorted by `source`. |

`upstream_state` is a string of 1 to 255 printable ASCII characters, or null.
It records a state marker that the adapter observed, such as the PDB's update ID or the timestamp of a PubChem bulk dump.
Other strings in `context`, apart from the `name` of the retrieval manifest, are 1 to 255 printable ASCII characters with no space.
The `name` of the retrieval manifest is a filename: the filename rules of section 9.6 alone give its form, and a name that breaks them is rejected with `lock.unsafe_name`.

### 9.12 Options of the Built-in Sources

`select.options` holds what only one adapter understands.
This document defines it for the three sources of provsnap 0.1.
For any other source ID the adapter defines it, under the general rules of section 9.1, and a reader without that adapter proceeds as section 13.2 says.

A reader knows the record sets of `rcsb` and of `pubchem` (section 11.4).
It rejects a lock that names any other record set of those two sources, with `lock.invalid_structure` (section 13.3 rule 5).
This holds for `select.record_sets`, and for the short name of every `content.record_sets` entry whose source ID is `rcsb` or `pubchem`, in a derived lock too.
The record sets of `chembl` are its queries, so their names are not a closed list.

**The source filter.**
A source filter keeps or drops records by the contributor that upstream names for each of them.
It has one shape wherever this section gives a member `sources`: on a heading entry and on the bioactivity part of a `pubchem` selection, on a query of a `chembl` selection, and on an `rcsb` selection.

| Member | Type | Constraint |
| --- | --- | --- |
| `exclude` | array of strings, or null | The values whose records are dropped. Sorted. Not empty. |
| `include` | array of strings, or null | The values whose records are kept. Sorted. Not empty. |

Both members are always present.
At most one of the two is not null, and both are null when the recipe states no filter.
A value is the stable key that upstream gives a contributor: for `pubchem` a DSN, the name under which a source deposits in PubChem, and for `chembl` a `src_id`.
The rules of the source filter follow.

1. **What passes.**
   A record passes when `include` is null or holds the record's value, and `exclude` is null or does not hold it.
   Values are compared as bytes.
2. **A record with no value.**
   A record for which upstream gives no value is in no list.
   So it passes a filter that excludes, and it does not pass a filter that includes.
3. **A value that upstream does not have.**
   When a lock is made from a recipe, a value that upstream does not have is rejected with `recipe.invalid_selection`.
   A rebuild from a lock does not apply this.
   A value that upstream has since dropped is a difference from upstream, which section 9.7 classes by the tier of the record set, and never a fault of a recipe.
4. **What a filter lists.**
   A filter drops a record that the selection discovers without listing it.
   Only a requested ID that a filter drops is listed, in the `missing` list of its part, with the reason `excluded_source` (section 9.4).

**`rcsb`.**
`{"files": [...], "filters": ..., "query": ..., "results_content_type": [...], "return_type": ..., "similarity": ..., "sources": ...}`.
All seven members are always present, with defaults written out (section 11.1 rule 4):

| Member | Type | Constraint |
| --- | --- | --- |
| `files` | array of strings | Sorted array of file kinds, each one of `assembly_mmcif`, `bcif`, `ccd_cif`, `mmcif`, `sf_cif`, `validation_cif`, or `validation_xml`. Not empty exactly when `select.record_sets` includes `files`. Legacy `.pdb` format is never supported. |
| `return_type` | string | One of `entry`, `polymer_entity`, `assembly`, or `non_polymer_entity`. Default `entry`. |
| `results_content_type` | array of strings | Sorted non-empty subset of `computational` and `experimental`. Default `["experimental"]`. |
| `sources` | object | A source filter on `provenance_source` (for example `PDB`, `AlphaFoldDB`, `ModelArchive`). Default `{"exclude": null, "include": null}`. |
| `filters` | object or null | Normalized structured Search API attribute filters, following the general rules of section 9.1 (floating-point thresholds are encoded as canonical RFC 8785 decimal strings so the lock holds no JSON floats). Non-empty when an object; null when no structured filters are stated. |
| `similarity` | array of objects or null | Non-empty array of normalized similarity clauses (`kind` in `chemical`, `sequence`, `structure`; floating-point cutoffs encoded as canonical RFC 8785 decimal strings), sorted by their canonical JSON. Null when none are stated. |
| `query` | string or null | Canonical RFC 8785 JSON text of a raw RCSB Search API v2 query. Not empty when a string; null when none is stated. Mutually exclusive with `filters` and `similarity`. |

Every ID in `select.ids` and `select.missing` matches `^pdb_[0-9a-z]{8}$` (experimental PDB) or `^(AF|MA)_[0-9A-Z_-]{4,64}$` (Computed Structure Models).
A Computed Structure Model ID in `select.ids` or `select.missing` is permitted only when `results_content_type` includes `computational`.
The record set `rcsb.files` describes its files (section 9.6): in a lock made from a recipe its `inputs` is `observed`, and so its `derived_from` is empty.
A reader checks this.

**`pubchem`.**
`{"assays": ..., "compounds": ..., "headings": ..., "registry": ...}`.
A `pubchem` selection has up to three **parts**, and at least one.
The whole-heading part selects annotations by heading, and it is the main use: it lists no compound IDs.
The named-compound part selects by the compound IDs that `select.ids` holds.
The bioactivity part selects by assay.
`options` records each part by itself, and a record set holds the union of the records that the parts select.

| Member | Type | Constraint |
| --- | --- | --- |
| `assays` | object or null | The bioactivity part. Null when the selection requests no assay. |
| `compounds` | object or null | The named-compound part. An object exactly when `select.ids` is not null. |
| `headings` | object or null | The whole-heading part. Null when the selection states no whole heading. |
| `registry` | object or null | The license registry of a label restriction (rule 4 below). An object exactly when a heading entry of the selection has `labels`. |

At least one of `assays`, `compounds`, and `headings` is an object.

An **annotation** is one source record as PubChem serves it under one heading.
A **heading entry** selects annotations of one heading, and has four members.

| Member | Type | Constraint |
| --- | --- | --- |
| `heading` | string | The leaf heading, which PubChem calls `TOCHeading`, exactly as PubChem spells it. Not empty. |
| `heading_type` | string | `Compound`. No other heading type is defined (section 13.3 rule 5). |
| `sources` | object | A source filter on the source of the annotation (rule 2). Its values are DSNs. |
| `labels` | array of strings, or null | A restriction to license labels, each a license ID (section 9.9 rule 1) that is not a reserved ID in any letter case. Sorted. Null when the entry states no such restriction, and never an empty array. |

A list of heading entries is sorted by `heading` and then by `heading_type`, each in the byte order of its UTF-8 form.
No two entries of one list share both.

The whole-heading part, `headings`:

| Member | Type | Constraint |
| --- | --- | --- |
| `entries` | array of heading entries | The headings that are read whole. Not empty. |
| `linked_compounds` | boolean | Whether the selection also takes the compounds that the annotations of this part link (rule 5). |
| `missing` | array of objects | The linked compounds that are not selected (section 9.4 rule 7). Sorted by `id`. Empty when `linked_compounds` is false. |

The named-compound part, `compounds`:

| Member | Type | Constraint |
| --- | --- | --- |
| `all_headings` | boolean | Whether every annotation that links a named compound is selected, under every heading (rule 6). |
| `headings` | array of heading entries | The headings whose annotations are selected for the named compounds. Empty when `all_headings` is true. |

The bioactivity part, `assays`:

| Member | Type | Constraint |
| --- | --- | --- |
| `entries` | array of objects | The assays that are read. Each has `aid`, `version`, and `revision`. Sorted by `aid` in byte order. |
| `sources` | object | A source filter on the depositor of the assay (rule 7). Its values are DSNs. |
| `missing` | array of objects | The requested assays that are not read (section 9.4 rule 7). Sorted by `id`. |

In an element of `assays.entries`, `aid` is the assay ID (AID) in the canonical form of section 11.2.
`version` and `revision` are the version and the revision of the assay that the lock pins, each an integer of at least 1.
They are the two numbers that PubChem gives the assay itself, and neither is the version of a result row.
A DSN is the name under which a source deposits in PubChem, exactly as PubChem spells it, and it is not empty.

A `pubchem` source has seven record sets.
The third column names the parts that **feed** each one.

| Record set | Holds | Fed by |
| --- | --- | --- |
| `annotation_compound_links` | One record for each link between a selected annotation and a compound. | The whole-heading part. The named-compound part, when it has an entry or `all_headings` is true. |
| `annotations` | One record for each selected annotation, with its text as served. An annotation record lists no compounds. | The same parts. |
| `bioactivities` | One record for each deposited row of an assay in `assays.entries`, at the pinned version. | The bioactivity part. |
| `bioactivity_compound_links` | One record for each link between such a row and a compound, as upstream served it when the lock was made. | The bioactivity part. |
| `bioactivity_summaries` | The summary rows that PubChem's bulk bioactivity file holds for the assays in `assays.entries`. | The bioactivity part. |
| `bioactivity_target_links` | One record for each link between an assay in `assays.entries` and a target. | The bioactivity part. |
| `compounds` | One record for each selected compound, with its structure and its computed properties. | The named-compound part. The whole-heading part, when `linked_compounds` is true. |

Under section 4.2 rule 4, the `_id` prefix of each record set is `pubchem.` and the name of the record set in the singular: `pubchem.annotation_compound_link`, `pubchem.annotation`, `pubchem.bioactivity`, `pubchem.bioactivity_compound_link`, `pubchem.bioactivity_summary`, `pubchem.bioactivity_target_link`, and `pubchem.compound`.
The rest of each `_id` template, and the columns of each record set, are fixed by the adapter's decision record (section 1.1).

The rules of a `pubchem` selection follow.
Other sections cite them as the `pubchem` rules of this section.

1. **Strings.**
   Headings, heading types, and the values of a source filter are compared as bytes.
   Nothing is trimmed, case-folded, or normalized (section 2.2).
2. **What a heading entry selects.**
   An entry selects an annotation of its heading and heading type when every restriction that it states holds.
   `sources` holds when the annotation passes that source filter by the DSN of its source (rule 13).
   `labels` holds when the license ID that the registry of rule 4 gives the annotation (section 9.9 rule 8) is an element of the list, compared as bytes.
   So the two restrictions intersect, and the elements of one list are alternatives.
   An entry that states neither selects every annotation of its heading.
3. **The heading list, and complete variants.**
   A writer reads PubChem's list of headings once in every run that reads annotations.
   That is a run that makes a lock from a recipe, and a rebuild from a lock.
   A lock records no list of headings.
   When a lock is made from a recipe, the writer rejects an entry whose `heading` the list does not hold for the entry's `heading_type`, with `recipe.invalid_selection`.
   So a misspelled heading stops the run, and never gives an empty selection in silence.
   The rejection belongs to the making of a lock from a recipe, and a rebuild from a lock does not apply it.
   On a rebuild, the list is the one that the rebuild's own run reads.
   It decides which complete variants an entry reads, and what `all_headings` stands for (rule 6), as the list of the first run did when the lock was made.
   An entry whose heading that list does not hold reads nothing.
   So a heading that PubChem has added or dropped since the lock was made can change what a rebuild selects.
   That is a difference from upstream, which is drift for these record sets (section 9.7), and never a fault of a recipe.
   PubChem serves some headings a second time, with the complete items of one source, under a heading whose name is the plain heading, one space, and `(Complete)`.
   An entry whose `heading` does not end with that space and `(Complete)` also selects the annotations of its variant, under the entry's own restrictions, exactly when the list holds a heading of that name with the same heading type.
   The variant is not written as an entry, and its annotations are records under their own heading.
   An entry may name a variant directly.
   It then selects the annotations of that heading alone, and it has no variant.
4. **The registry of a label restriction.**
   `registry` has the two members of `licensing.registry`, in the same forms: `version` and `sha256` (section 9.9).
   It names the registry whose rules gave each annotation the license ID that rule 2 compares.
   A label selects by a license that the registry assigns.
   So the selection of an entry with `labels` depends on the registry, and `content` and `snapshot_id` depend on it too (section 14).
   When no entry has `labels`, `registry` is null, and `content` depends on no registry.
   A reader checks that `registry` is an object exactly when an entry has `labels`, and checks its form.
   A reader MUST NOT reject a lock because `registry` differs from `licensing.registry`: a lock that is assessed again under a newer registry keeps its `content` and takes a new `licensing` (section 9.8).
5. **The whole-heading part.**
   It selects every annotation that one of its entries selects, whatever compounds the annotation links.
   Those annotations are not listed in `select`: they are the records of `annotations`.
   When `linked_compounds` is true, the selection also takes the `compounds` record of every compound that a selected annotation of this part links.
   A writer MUST list a linked compound whose record upstream does not return in the part's `missing`, in the canonical form of a compound ID.
   Its reason is `removed` or `not_found`, by rules 3 and 4 of section 9.4.
   A compound that an otherwise successful answer leaves out is `not_found`: a link alone does not show that upstream ever served the compound's record.
   A linked compound that `select.missing` lists as well has the same reason in both lists (section 9.4 rule 7).
   A named compound that is selected was returned, so it is not missing as a linked compound: an ID of this list that `select.ids` holds is in `select.missing` as well.
   A reader checks both.
6. **The named-compound part.**
   `select.ids` holds the named compounds and no other ID, and `select.missing` accounts for them (section 9.4 rule 1).
   A writer MUST resolve every named compound against PubChem's compound records, whatever record sets are selected and whichever path serves the annotations.
   It MUST read the compound's public date when the selection has a window.
   Without that, a compound that PubChem does not have would link no annotation and leave no trace, and `select.missing` would depend on the fetch path.
   A named compound is selected when upstream returns it and it passes the window, if the selection has one.
   The part takes the `compounds` record of each selected named compound.
   It selects an annotation when the annotation links a selected named compound and an entry of the part's `headings` selects it.
   `all_headings` stands for an entry with no restriction for every heading of heading type `Compound` that PubChem's list of headings holds in the run, complete variants included (rule 3).
   So every annotation that links a selected named compound is then selected.
   With `all_headings` false and no entry, the part selects no annotation: it asks for structures and computed properties only.
   A compound's own record holds no complete variant.
   So a writer MUST read the variant annotations of named compounds from the pages of the variant heading, and keep those that link a selected named compound, whatever path serves the plain headings.
   The part then selects the same records on every path.
   A window tests the named compounds, which are the selection units of a `pubchem` selection (section 9.5), and it tests nothing else.
   So `select.window` is null when `select.ids` is null.
   It is also null when `linked_compounds` is true.
   A linked compound is not tested, so a compound that the window excludes as a named compound, and that an annotation links, would otherwise be listed as missing and selected at once.
   With these rules, a compound that `select.missing` lists has no record in `compounds`.
7. **The bioactivity part.**
   A recipe requests assays by AID, and states no version (section 11.2).
   A writer MUST resolve every requested AID when it makes the lock.
   An assay that is read is in `entries`, with the version and the revision that upstream served as current at that time.
   The lock can hold a version and a revision that are integers from 1 to 2^53 - 1, and no other.
   An assay that is read, and that upstream serves without one of the two or with one outside that range, cannot be pinned.
   A revision of 0 is such a case.
   That is an upstream failure, and no lock is written.
   The source filter comes first: an assay that does not pass it is not pinned, so it is listed in `missing` whatever version and revision upstream serves for it.
   Every other requested AID is in `missing`.
   So `entries` and `missing` share no ID, and they are not both empty.
   The value of an assay is the DSN that its description gives for its depositor, and the assay passes or not by the rules of the source filter.
   An assay whose description gives no DSN, or an empty one, has no value.
   With both null every assay passes, and the rows that ChEMBL deposited are selected like any others.
   A requested assay that upstream serves and that does not pass is listed in `missing` with the reason `excluded_source`.
   That reason is used only when `exclude` or `include` is not null.
   A requested assay that upstream does not serve is listed with `removed` or `not_found`, by rules 3 and 4 of section 9.4.
   No other reason is used in this list.
   Both bioactivity paths take this explicit list of assays, the bulk file included.
   A lock is at most 64 MiB (section 13.1), so in the file form of section 9.1 rule 5 one selection holds about 490,000 assays.
8. **What the parts feed.**
   Every record set in `select.record_sets` is fed by a part of the selection, and every part of the selection feeds a record set in `select.record_sets`.
   When the named-compound part has an entry or `all_headings` is true, `select.record_sets` includes `annotations` or `annotation_compound_links`.
   When `linked_compounds` is true, `select.record_sets` includes `compounds`.
9. **Union.**
   A record set holds the records that any part selects for it, and it MUST NOT hold a record twice.
   A record is the same whichever part selected it and whichever fetch path served it (section 14), so the union is well-defined.
   For an annotation that the whole-heading part selects, `annotation_compound_links` holds every compound link of the annotation.
   For an annotation that only the named-compound part selects, it holds the links to the selected named compounds and no other.
10. **Tiers and inputs of the bioactivity record sets.**
    The responses of the per-assay path and the bulk bioactivity file are observed artifacts (section 8.4).
    So in a lock made from a recipe each of the four bioactivity record sets has `"inputs": "observed"` and an empty `derived_from`.
    The tier of `pubchem.bioactivities` is `exact` or `forward`.
    It may be `exact` although its inputs are observed: the selection pins the version and the revision of every assay, which section 9.7 admits for `exact`.
    A tier says what upstream lets a rebuild prove, and not how an artifact is classed.
    `exact` rests on evidence: a repeat read must have shown that upstream serves a pinned version again, byte for byte.
    The adapter's decision record states which of the two tiers each version of its transform writes, and it states `forward` when that evidence fails.
    A writer does not choose between them (section 9.7).
    The tier of `pubchem.bioactivity_summaries` is `dated` or `forward`: PubChem rewrites the bulk file in place, so summary rows are `dated` at best.
    The tier of `pubchem.bioactivity_compound_links` and of `pubchem.bioactivity_target_links` is `forward`, as for every other record set that is read from PubChem's interfaces.
    A reader checks this rule in a lock whose `content.parents` is empty.
11. **IDs.**
    Every ID in `select.ids`, in `select.missing`, and in `headings.missing` is a compound ID.
    Every `aid`, and every ID in `assays.missing`, is an assay ID.
    Each matches `^[1-9][0-9]{0,15}$`, and its value is at most 2^53 - 1.
    `select.missing` is empty when `select.ids` is null (section 9.4 rule 7).
12. **Copies of one annotation.**
    An annotation is identified by its `ANID`, its heading, and its heading type.
    Upstream can serve one annotation more than once in one run.
    Each named compound's own record holds the annotations that link that compound, so an annotation that links two named compounds arrives twice.
    A heading's pages can hold it as well.
    A writer compares the copies of one annotation before any restriction applies, among the copies that the parts read.
    The whole-heading part reads every copy under a heading that it reads.
    The named-compound part reads a copy under a heading that it reads when that copy links a selected named compound, and it reads no other copy.
    So the test is made for each copy, and not once for the annotation.
    A copy that links no selected named compound stands in the record of a compound that the selection does not select, which a writer does not read.
    It is not compared, also when another copy of the same annotation is read and the two disagree.
    Copies that agree in every hashed value and in their license keys (section 9.9 rule 6) are one annotation.
    It is one record, and it links every compound that one of its copies links.
    Two copies agree in every hashed value when their record objects (section 4.3) have the same canonical JSON, and so their records have one record hash.
    Each value is compared as section 3.2 maps it under the type of its column, and never as upstream spells it.
    So two spellings of one number, such as `1` and `1.0` in a `float64` column, are one value.
    Two copies agree in their license keys when every key of each is a key of the other, in any order.
    Two keys are the same when, in every key column, both hold null or both hold strings that are equal as bytes, with no trimming.
    The license that a registry derives from the keys is not what is compared.
    Copies that disagree in a hashed value or in a license key are two records with one `_id`.
    They are rejected with `record.duplicate_id` (section 6.1), and the fault lies upstream (section 1.6).
    An annotation of a heading that no part reads is not compared.
13. **The source table.**
    PubChem gives each source two names: a DSN, which it does not change, and a display name, which it has changed over the years.
    A lock records DSNs only.
    A writer that needs the DSN of a source reads PubChem's source table, once in a run, and takes from it the DSN and the display name of every source.
    An annotation carries the display name of its source, as `SourceName`.
    Its DSN is that of the one source to which the table gives that display name.
    An annotation whose `SourceName` is the display name of no source in the table, or of two, has no value.
    A recipe may write a source by its DSN or by its current display name.
    When a lock is made, each name is resolved through the table to one DSN, and two names of one source are one value.
    A name that the table holds neither as a DSN nor as a display name is rejected, by rule 3 of the source filter.
    So is a name that the table gives to two sources: as the DSN of one and the display name of another, or as the display name of both.
    The empty string is no display name: a row of the table whose display name is empty is found by its DSN alone.
    So the empty string in a recipe names no source and is rejected, and an annotation whose `SourceName` is empty has no value.
    The rules of a license registry name a `pubchem` source by its DSN as well.
    So where a key of a `pubchem` record names a source (section 9.9 rule 6), it holds the DSN, and a rule keeps matching after a rename.
    The key of an annotation whose source has no DSN holds null in that place.

**`chembl`.**
`{"queries": [...]}`.
`queries` is sorted by `name`, and `select.record_sets` equals the list of query names.
`select.ids` is null.
Each query:

| Member | Type | Constraint |
| --- | --- | --- |
| `name` | string | The record set's short name. Matches `^[a-z][a-z0-9_]{0,63}$`. |
| `sql` | string | The query text exactly as the recipe supplied it. Not empty. |
| `id_prefix` | string | The prefix of the record set's `_id` values (section 4.2). Matches `^[a-z0-9][a-z0-9._-]{0,63}$`. |
| `key` | array of strings | The names of the columns that form the `_id`. Sorted by name, so it has no repeats. Not empty. Each names a declared column of type `int` or `string` with `nullable: false` and `hashed: true`. |
| `public_year` | string or null | The name of a declared column of type `int` that gives the publication year, or null. |
| `source_column` | string or null | The name of a declared column of type `int` with `hashed: true` that gives the `src_id` of a row, or null. Null exactly when both lists of `sources` are null. |
| `sources` | object | A source filter on the value of `source_column` (rule 8). Each value is a `src_id` in decimal: it matches `^(0|[1-9][0-9]{0,15})$`, and it is at most 2^53 - 1. |
| `columns` | array of objects | The declared output columns, sorted by `name`. Each is a field object exactly as in section 5.2. No name starts with `_`. |

1. The record set's schema description is the declared columns plus these three standard fields, exactly as written here:

    ```text
    {"name": "_id", "type": "string", "nullable": false, "hashed": true, "role": "key"}
    {"name": "_public_on", "type": "date32", "nullable": true, "hashed": true, "role": "date.public",
     "basis": "publication year of the source document", "bound": "lower_bound", "accession": false}
    {"name": "_public_precision", "type": "string", "nullable": false, "hashed": true, "role": null}
    ```

2. A `columns` array that does not form a valid description with those three fields is rejected: with `lock.invalid_structure` when it is read from a lock, and with the code of section 5 when a description is built from it.
   In a lock made from a recipe, the `schema_sha256` of the record set `chembl.<name>` MUST equal the hash of that description (section 5.5); a reader rejects a difference with `lock.invalid_structure`.
3. The `_id` of a row is `id_prefix`, a colon, and the row's `key` values as components (section 4.2), joined by `/`.
   The components follow the order of `key`, which is the sorted order of the column names; the order in which a recipe names its key columns does not matter.
   With `id_prefix` `chembl.activity` and one key value 1001, the `_id` is `chembl.activity:1001`.
4. When `public_year` names a column, a record's `_public_on` is January 1 of that year with precision `year`, and a null year gives a null date with precision `unknown`.
   A year outside 1 to 9999 is rejected with `canonical.date_out_of_range`.
   When `public_year` is null, every record has precision `unknown`.
5. The SQL text is hostile input to every reader, exactly as it is in a recipe.
6. The publication year is a lower bound: a record enters ChEMBL after its paper appears, so the record was public at this source no earlier than that year.
   `accession` is false, because a later release can add a record with an earlier year.
7. A verifier that has the lock checks each record of a query record set against rules 3 and 4: its `_id`, `_public_on`, and `_public_precision` are the values that those rules give for its own columns.
   It also checks the record against rule 8: the value of its `source_column` passes the `sources` of its query.
   A record that disagrees is rejected with `record.invalid_value`.
8. A query that states a source filter names, as `source_column`, the declared column that gives the `src_id` of each row.
   The filter tests each row after the statement runs, as the window tests the column that `public_year` names.
   The value of a row is the decimal form of the integer in that column, and a row with a null there has no value.
   A row is a candidate of the window (section 9.5 rule 3) only when it passes the filter, and it is selected when it passes both.
   When a lock is made, a `src_id` that the `source` table of the pinned release does not hold is rejected, by rule 3 of the source filter.

Vectors: `query-id-*`, `query-standard-*`, `query-record-*`, `query-source-filter-*`, `lock-pubchem-*`, `pubchem-selects-*`, `pubchem-rebuild-*`, `lock-chembl-source-filter`.

## 10. The `snapshot_id` and `licensing_id` Identifiers

### 10.1 `snapshot_id`

`snapshot_id = digest(JCS(content))`, where `content` is the parsed JSON value of the lock's `content` member.

1. The input is the parsed value: objects, arrays, strings, integers, booleans, and `null`.
   It is never the text of the file, and never the output of a data model that could add, drop, or default a member.
2. Under the general rules of section 9.1, `JCS(content)` has a simple form: object members sorted by key in ASCII byte order; arrays in their stored order; no whitespace; strings escaped by section 2.3.3; integers as decimal digits.
3. A writer computes the ID over the same value it writes.
   A reader recomputes it over the value it parsed (section 13.1).

Vectors: `lock-snapshot-id` (a complete lock), `lock-minimal-snapshot-id`, `lock-file-layout-ignored`.
Appendix C shows both locks.

### 10.2 `licensing_id`

`licensing_id = digest(JCS(licensing))`, with the same rules.

`licensing` is tied to `content` by record-set names, and by the `_id` values in the leaves of each license root.
`licensing_id` does not cover `snapshot_id`.

Vectors: `lock-licensing-id`, `lock-minimal-licensing-id`, `lock-licensing-reserved-license`.

### 10.3 Sensitivity

1. Changing any leaf value of `content` changes `snapshot_id`.
2. Changing anything in `context` changes neither ID.
3. Changing anything in `licensing` changes `licensing_id` and does not change `snapshot_id`.
   Two locks with one `snapshot_id` and two `licensing_id` values hold the same data under two license assessments.
4. Changing a record's hashed value changes its record hash, its record set's data root, and `snapshot_id`.
   Changing a record's license changes its record set's license root and `licensing_id` only.
5. One ID stands for one content.
   Two locks with one `snapshot_id` have the same `content`, and two locks with one `licensing_id` have the same `licensing`.
   An operation that compares two locks, or two summaries of locks, MUST reject a pair that has one `snapshot_id` and differs in the names of its record sets, in a record count, in a schema hash, or in a data root.
   The condition is `lock.snapshot_id_mismatch`: at least one of the two IDs is not the digest of the content that it comes with.
   A pair that has one `licensing_id` and differs in the names of its record sets or in a license root is rejected with `lock.licensing_id_mismatch`.
   Both are integrity failures (section 1.6).
   Two locks that a reader has checked (section 13.1) cannot differ in this way unless SHA-256 has collided, so in practice the condition shows a summary that was not made from a checked lock.

Vectors: `lock-leaf-changed-root`, `lock-leaf-changed-tier`, `lock-leaf-changed-missing-reason`, `lock-leaf-changed-closed`, `lock-leaf-changed-sql`, `lock-leaf-changed-transform-version`, `lock-leaf-changed-label-registry`, `lock-context-changed`, `lock-licensing-changed`, `lock-minimal-context-changed`, `lock-minimal-content-leaf-changed`, `pair-*`.

## 11. Recipe Normalization

A recipe is normalized before anything from it enters `content`, so that choices of layout in the recipe and its side files do not change the snapshot ID.
This section defines the normalized result.
The recipe model, with the TOML spelling of its members, belongs to provsnap.
This section names a member only where a rule needs it, and the examples are informative.

### 11.1 General Rules

1. The order of `[[source]]` tables in a recipe does not matter: `content.sources` is sorted by `id`.
   A recipe that names one source ID twice is rejected with `recipe.duplicate_source`.
2. An ID list is canonicalized element by element, deduplicated, and sorted in byte order (section 11.2).
   The order, letter case, and duplicates of the list in the recipe do not matter.
3. A list of record sets, file kinds, license labels, or values of a source filter is deduplicated and sorted.
   Its elements are matched exactly and are not case-folded.
   A list of heading entries is normalized as section 11.4 rule 3 lays out.
4. A value that the recipe omits takes a default, and the default is written out in `content`.
   Section 11.4 fixes the defaults of the built-in sources; the specification of any other adapter fixes its own.
   Two recipes that differ only in spelling out a default give one `content`.
   A default belongs to a part of a selection: it is written out for a part that the selection states, and a recipe cannot spell it out for a part that it does not state (section 11.4 rule 3).
5. A path in a recipe never enters `content`.
   The content of a query file does (section 11.5).
6. `content.name` and `content.version` are the recipe's `name` and `version`, unchanged.
   A name or a version that breaks its pattern (section 9.2) is rejected with `recipe.invalid_name`.
7. A recipe is a file of TOML text in UTF-8, in **TOML version 1.0.0**.
   A recipe file is at most 67,108,864 bytes (64 MiB), which is the size cap of a lockfile (section 13.1).
   A larger file is rejected with `recipe.too_large`.
   The size is tested first, on the bytes of the file and before they are decoded.
   So a larger file has this condition whatever else is wrong with it, and nothing in it is read.
   The cap is on the recipe file alone.
   It is not part of step (a) below, so it sets no cap for a license registry (section 9.9 rule 10), and this document sets none for a file that the recipe names.
   A recipe file that is not well-formed UTF-8, or that starts with a byte-order mark, is rejected with `canonical.invalid_unicode` (section 2.2).
   The file is then read in two steps.
   A failure of either step is `recipe.invalid_structure`.
    - **(a) TOML 1.0.0.**
      The text is parsed as TOML 1.0.0.
      Text that TOML 1.0.0 does not allow is rejected, whatever later version the parser of an implementation reads.
      TOML 1.1.0 added four things to the syntax, and each is rejected.
      They are a newline, or a comma after the last pair, between the braces of an inline table; the escape `\xHH` in a basic string; the escape `\e` in a basic string; and a time or a date-time without seconds.
      Inside a comment or a literal string each of these is ordinary text and is accepted.
      The outcome MUST NOT depend on the version of a TOML library, on the version or a setting of an interpreter, or on how deep the calls of an implementation are when it reads the text.
      Four limits belong to this step.
      Each is decided by the text, so that no conversion and no limit of an interpreter decides it:
        - **Integers.**
          An integer value is from -2^63 to 2^63 - 1, in every base.
          TOML 1.0.0 requires an error for an integer that 64 bits cannot hold.
          An integer outside the range is rejected, however long its text is.
          A bare key of digits is a key and not an integer, whatever its length.
        - **Floats.**
          The value of a float is the binary64 value nearest to its text, and a tie goes to the even significand, as section 3.3 converts decimal text.
          A float that is written with digits, and whose nearest binary64 value is an infinity, is rejected: `1e400` is not `inf`.
          The values `inf` and `nan`, written so, with a sign or without one, are TOML 1.0.0 and pass this step.
          `nan`, `+nan`, and `-nan` are one value.
          A float that rounds to zero passes too.
        - **Nesting.**
          Arrays and inline tables nest at most 32 deep within one value.
          An array or an inline table that is the value of a key is at depth 1, as in section 2.6.
          A deeper value is rejected.
          A bracket in a string or in a comment does not count.
          Neither do the parts of a key, which have the limit that follows.
        - **Keys.**
          A key has at most 32 parts, and a key of more parts is rejected.
          A key stands in one of four places: before the equals sign of a pair, in a table header (`[a.b]`), in the header of an array of tables (`[[a.b]]`), and before the equals sign of a pair in an inline table.
          Its parts are the bare keys and the quoted keys that its dots join.
          So a key has one part more than it has dots outside quotation marks.
          A quoted key, basic or literal, is one part whatever it holds: `"a.b"` is a key of one part, and `a."b.c".d` is a key of three.
          Spaces and tabs around a dot change nothing.
          Digits and a dot before an equals sign are a key and not a float: `3.14 = 1` has a key of two parts.
          Each key is counted alone.
          The parts of a header are not added to the parts of a key under it, and the parts of a key in an inline table are not added to the parts of the key whose value that table is.

        Step (a) also fixes three readings that TOML 1.0.0 leaves to the parser or takes from RFC 3339, and in which TOML libraries may differ:

        - **Line endings.**
          A carriage return that a linefeed follows is read, together with it, as one linefeed, everywhere in the text.
          So a multiline string holds one linefeed where the file has the pair.
          A carriage return that no linefeed follows is rejected wherever it stands, as TOML 1.0.0 has it.
        - **Dates.**
          A date or a date-time in the year 0000 is rejected, although RFC 3339 can write it: the calendar starts at 0001-01-01 (section 2.4).
          A day that its month does not have is rejected, as RFC 3339 has it.
          A UTC offset is not applied in this step, so a date-time whose instant in UTC lies outside the calendar passes it.
        - **Times.**
          The seconds of a time run from 00 to 59.
          The seconds `60`, with which RFC 3339 writes a leap second, are rejected.
          A fraction of a second may have any number of digits.
          No rule of this document reads the value of a time or of a date-time, so the precision that an implementation keeps changes no outcome.

        The syntax of TOML 1.0.0 is ASCII, and this step reads it so.
      A digit is `0` to `9`.
      A bare key holds ASCII letters, ASCII digits, `-`, and `_`.
      Whitespace is the space and the tab.
      A line ends with a linefeed.
      No other character takes one of these roles, whatever class the Unicode Standard gives it: `U+00A0` is not whitespace, `U+2028` does not end a line, and `U+FF11` is not a digit.
      Two keys are one key only when they hold the same code points, and nothing is normalized.
      An escape may name any Unicode scalar value, assigned or not.
      So the outcome does not depend on the version of the Unicode data that an implementation holds.

        An implementation MUST reject a text that is beyond one of the four limits, and MUST NOT fail in another way, such as by exhausting its stack.
      It MUST NOT reject a text that is within them for a limit of its own, such as a limit on recursion: a text within the limits is read alike by every implementation.

    - **(b) The recipe model.**
      The parsed document is checked against the recipe model.
      A member that is unknown, absent, or of the wrong type breaks the model.
      The limits of step (a) hold for each key and for each value, and not for the document as a whole.
      A header, a key under it, and the keys of the inline tables in its value add up, so a value can lie under 1,088 keys: 32, then 32, then 32 times 32.
      The recipe model is far shallower, so such a document breaks it.
      An implementation MUST report that with `recipe.invalid_structure`, and MUST NOT fail in another way, such as by exhausting its stack.

    A value of the right type that breaks a rule of this section has the condition that the rule names.

8. A recipe that names a source ID for which the tool has no adapter is rejected with `lock.unknown_source`.
   The condition is that of section 13.2, met when the recipe is read.

Vectors: `recipe-*`, `toml-*`.

The `toml-*` vectors give TOML text that is not a whole recipe.
They test step (a) of rule 7 alone, before any recipe model is applied.
A license registry in TOML is read by the same step (section 9.9 rule 10), so they hold for a registry as well, with `registry.invalid` as the condition.

### 11.2 Identifiers

Each ID token is matched whole against its source's grammar.
A token that does not match is rejected with `recipe.invalid_id`.
This rule trims nothing: how tokens are separated in an ID file belongs to the recipe model.

An ID list that a recipe states, in the recipe itself or in a file that it names, holds at least one ID.
A list with no ID is rejected with `recipe.invalid_selection`: an empty array, or an ID file that holds no ID.
A file that holds nothing but the six ASCII whitespace characters of section 7.1 holds no ID, however the recipe model separates tokens.
An empty list is never read as no list.
For a source that can discover its units, that reading would turn an empty file into a selection of everything in the window.
For a `pubchem` selection, it would drop a part without a word.

**`rcsb` (extended PDB entry and Computed Structure Model IDs).**
For experimental PDB entries, recipes MUST supply the 12-character extended PDB ID (`pdb_` followed by eight characters from `0-9A-Za-z`); legacy four-character PDB codes (such as `6OAV`) are rejected with `recipe.invalid_id`.
The canonical form is ASCII lowercase (`pdb_` followed by eight characters from `0-9a-z`).
For Computed Structure Models (CSMs), the canonical form is the uppercase RCSB model identifier beginning with `AF_` or `MA_`.

| Token matches | Canonical form |
| --- | --- |
| `^[Pp][Dd][Bb]_[0-9A-Za-z]{8}$` (an extended PDB ID) | The token in ASCII lowercase |
| `^([Aa][Ff]|[Mm][Aa])_[0-9A-Za-z_-]{4,64}$` (a CSM ID) | The token in ASCII uppercase |

So `PDB_00006OAV` becomes `pdb_00006oav`, and `af_afp00533f1` becomes `AF_AFP00533F1`.
CSM IDs are accepted in a recipe's `rcsb` selection only when `results_content_type` includes `computational`.

**`pubchem` (compound IDs).**
A token MUST match `^0*[1-9][0-9]*$`.
The canonical form is its value in decimal with no leading zeros, and the value MUST NOT exceed 2^53 - 1; a larger value is a `recipe.invalid_id`.
So `002244` becomes `2244`.
The canonical forms are strings and sort in byte order: `"10"`, `"150000000"`, `"2244"`.

**`pubchem` (assay IDs).**
An assay ID (AID) has the grammar and the canonical form of a compound ID.
A token MUST match `^0*[1-9][0-9]*$`, the canonical form is its value in decimal with no leading zeros, and a value above 2^53 - 1 is a `recipe.invalid_id`.
A list of AIDs is normalized as an ID list is: canonicalized, deduplicated, and sorted in byte order.
Like an ID list, it holds at least one ID, and an empty one is rejected with `recipe.invalid_selection`.
It is not the ID list of the selection: `select.ids` holds compound IDs only (section 9.4 rule 7).
A token names an assay and nothing more.
A recipe cannot state a version or a revision, so `1000.2` is not an AID: both are resolved when the lock is made (section 9.12).
Compound IDs and assay IDs are IDs of two kinds.
`1000` in one list and `1000` in the other name two different things, and no rule compares them.

**Other sources** state their grammar and canonical form in the adapter's decision record.
The canonical form MUST be ASCII and MUST be unique for each upstream entity.

Vectors: `norm-pdb-ids`, `norm-pubchem-cids`, `norm-pdb-id-too-short-rejected`, `norm-pdb-id-bad-extended-rejected`, `norm-pdb-id-whitespace-rejected`, `norm-cid-zero-rejected`, `norm-cid-signed-rejected`, `norm-cid-non-ascii-digit-rejected`, `norm-pdb-ids-empty-rejected`, `norm-pubchem-cids-empty-rejected`, `norm-id-file-only-whitespace-rejected`, `norm-pubchem-aids`, `norm-pubchem-aids-empty-rejected`, `norm-aid-zero-rejected`, `norm-aid-with-version-rejected`, `norm-aid-above-2pow53-rejected`.

### 11.3 The Pin

| The recipe states | `pin` |
| --- | --- |
| `as_of`, a date | `{"kind": "as_of", "as_of": <that date>, "release": <resolved>}` |
| `release`, a string | `{"kind": "release", "as_of": null, "release": <canonical form>}` |
| Neither, for a source without releases | `{"kind": "rolling", "as_of": null, "release": null}` |

1. A source that has releases takes exactly one of `as_of` and `release`, and the one its adapter accepts.
   A source without releases takes neither.
   A recipe that states both, that states neither for a source with releases, or that states either for a source without releases, is rejected with `recipe.invalid_pin`.
   A stated `release` that upstream does not list is rejected with the same code.
2. For `as_of`, the resolved release is the newest release of the source whose release date is on or before `as_of`.
   When two releases share that date, the one whose identifier sorts last in byte order is taken.
   A writer MUST reject an `as_of` that is later than the release date of the newest release upstream reports during the run.
   An `as_of` earlier than the source's first release is rejected too.
   Both are a `recipe.invalid_pin`.
   The resolution uses the release history from upstream and never the local clock.
3. A release identifier is written in the source's canonical form.
   For `rcsb` it is the weekly update ID, such as `2026_47`.
   For `chembl` it is the release label as it appears in the release's filenames, such as `37`.

Vectors: `pin-*`.

### 11.4 Window, Record Sets, and Options

1. A recipe window `public = { since = ..., before = ... }` becomes `select.window` with `role: date.public` and the two bounds as date strings.
   A TOML local date means that UTC date.
   A date-time is rejected with `date.invalid`.
   `closed` and `excluded` are computed by sections 12.4 and 9.5.
2. **`rcsb`.**
   The record sets are `assemblies`, `binding_affinities`, `citations`, `entries`, `files`, `ligands`, `nonpolymer_instances`, `polymer_entities`, and `polymer_instances`.
   The file kinds are `assembly_mmcif`, `bcif`, `ccd_cif`, `mmcif`, `sf_cif`, `validation_cif`, and `validation_xml`.
   When the recipe states no record sets, the selection has `entries`, `ligands`, and `polymer_entities`, and `files` as well when the recipe states file kinds.
   When `files` is selected and the recipe states no kind, the kind is `mmcif`.
   `options.files` is the list of kinds, deduplicated and sorted, and is empty when `files` is not selected.
   `options.results_content_type` is deduplicated and sorted from `computational` and `experimental`, defaulting to `["experimental"]`.
   `options.sources` is normalized as a source filter (rule 8), defaulting to `{"exclude": null, "include": null}`.
   `options.return_type` defaults to `entry`.
   When the recipe states `[source.select.search]`, `query` and `query_file` are mutually exclusive and mutually exclusive with `filters` and `similarity`, and a raw JSON query is canonicalized with RFC 8785 before entering `options.query`; unused `filters`, `similarity`, and `query` are `null`.
3. **`pubchem`.**
   The record sets are `annotation_compound_links`, `annotations`, `bioactivities`, `bioactivity_compound_links`, `bioactivity_summaries`, `bioactivity_target_links`, and `compounds`.
   A selection states up to three parts: whole headings, named compounds, and assays (section 9.12).
   Normalization fixes the `options` object of section 9.12 as far as the recipe decides it, with every default written out.
   It leaves to the writer what only upstream decides when the lock is made: `assays.entries`, with the version and the revision of each assay, and the three `missing` lists (sections 9.4 and 9.12).
    - **Heading entries.**
      The whole-heading part and the named-compound part each take a list of heading entries.
      An entry states its heading.
      A heading type that it omits is `Compound`, and a restriction that it omits is null.
      The source filter of an entry is normalized by rule 8, and its `labels` are deduplicated and sorted.
      Entries of one list that are then equal in all four members are one entry.
      Two entries of one list that share `heading` and `heading_type` and differ in a restriction are rejected: one list selects one heading once.
      The two lists are normalized apart, so one heading may stand in both, with other restrictions in each.
    - **Labels.**
      A label MUST NOT be a reserved ID, in any letter case (section 9.9 rules 3 and 4).
      That is checked first and by itself, and it needs no registry.
      A label that is not reserved is resolved against the license registry that the run assesses with.
      It MUST be a license ID that a rule of this registry assigns to records of `pubchem.annotations`, compared as bytes (section 9.9 rule 5).
      When an entry has `labels`, `options.registry` is the `version` and the `sha256` of that registry.
      Otherwise, it is null.
    - **The heading list.**
      When a lock is made from a recipe, every entry is checked against PubChem's list of headings (section 9.12, `pubchem` rule 3).
      An entry whose heading the list does not hold for its heading type is rejected with `recipe.invalid_selection`, as a stated release that upstream does not list is rejected (section 11.3).
      Headings and heading types are compared as bytes.
    - **Named compounds.**
      The named compounds are the ID list of the selection (section 11.2).
      `all_headings` is false unless the recipe sets it to true.
    - **Assays.**
      The requested assays are a list of AIDs (section 11.2).
      The part may state a source filter on the depositors of its assays (rule 8).
    - **Linked compounds.**
      A selection with whole headings has `linked_compounds`, and no other selection has it.
      It is what the recipe states for it.
      When the recipe does not state it, it is true exactly when the record sets of the selection include `compounds`.
      A window does not stand beside linked compounds, so a selection that states a window and whole headings sets it to false, or states record sets without `compounds`.
    - **Default record sets.**
      When the recipe states no record sets, the selection has the default record sets of every part that it states.
      The whole-heading part gives `annotations` and `annotation_compound_links`, and `compounds` as well unless the recipe sets `linked_compounds` to false.
      The named-compound part gives `compounds`, and `annotations` and `annotation_compound_links` as well when it has an entry or `all_headings` is true.
      The bioactivity part gives `bioactivities`, `bioactivity_compound_links`, and `bioactivity_target_links`.
      `bioactivity_summaries` is in no default: the bulk file is read only when a recipe names that record set.
    - **What is rejected.**
      A `pubchem` selection that combines its parts wrongly is rejected with `recipe.invalid_selection`.
      That is so when it states entries or `all_headings` for named compounds and names no compound, or states an entry beside `all_headings` set to true.
      It is so when it states `linked_compounds` and no whole heading, or sets it to true while its record sets leave out `compounds`.
      It is so when it states a source filter for assays and requests no assay.
      It is so when it states a window and names no compound, or states a window while `linked_compounds` is true.
      It is so when it selects a record set that no stated part feeds, or states a part that feeds none of its record sets (section 9.12, `pubchem` rule 8).
      A label that no rule of the registry assigns to an annotation, or that is a reserved ID, is rejected in the same way.
      So is an entry whose heading PubChem's list of headings lacks.
4. **`chembl`.**
   The record sets are the declared queries (section 11.5).
5. A selection is rejected with `recipe.invalid_selection` when it names a record set, a file kind, or a heading type the source does not have, or states an empty list of record sets.
   It is rejected in the same way when it states file kinds without selecting `files`, or states a heading that is the empty string.
   An empty list of file kinds, or of heading entries, is the same as none stated.
   This holds on every source, also on one that takes no such part: an empty list states nothing, so rule 7 has nothing to reject.
   No other list of a selection may be empty.
   An empty list of record sets, an empty ID list, and an empty list of AIDs (section 11.2) are rejected, because leaving those lists out means something else: the default record sets, discovery, or a selection without that part.
   An empty list of labels is rejected too, and so is an empty list of a source filter (rule 8).
6. The defaults of rules 2 and 3 are frozen for lock version 1.
   A revision of this document may add a record set, a file kind, or a heading type to a built-in source (section 13.3), but never to a default: a new one is selected only when a recipe names it.
   A recipe that does not change therefore normalizes to the same selection under every revision.
7. A selection states only the parts that its source takes, and every part that its source needs.
   A selection that states another part, or lacks a needed one, is rejected with `recipe.invalid_selection`.

    | Source | Takes | Needs |
    | --- | --- | --- |
    | `rcsb` | an ID list, a window, record sets, file kinds | |
    | `pubchem` | whole headings; named compounds, which are its ID list, with their own headings or `all_headings`; assays, with a source filter; `linked_compounds`; a window; record sets | whole headings, named compounds, or assays, at least one |
    | `chembl` | a window, queries | at least one query |

    So file kinds on a `pubchem` source, headings on an `rcsb` source, queries on an `rcsb` source, and an ID list on a `chembl` source are each rejected.
   A `pubchem` selection that states only record sets has none of its three parts, and is rejected.
   A `chembl` selection states no record sets: its queries are its record sets.

8. A source filter that a recipe states gives exactly one list, to include or to exclude (section 9.12).
   A filter that gives both lists, or neither, or an empty list, is rejected with `recipe.invalid_selection`.
   The values of its list are resolved to the keys that the lock records, and then deduplicated and sorted in byte order.
   A filter that the recipe does not state is recorded with both lists null.
   For `pubchem`, a value is a DSN or a current display name, resolved through PubChem's source table (section 9.12, `pubchem` rule 13).
   For `chembl`, a value is the token of a `src_id`.
   It is matched whole against `^[0-9]+$`, and its canonical form is its value in decimal with no leading zeros, which is at most 2^53 - 1.
   How a recipe writes the token, as a string or as an integer, belongs to the recipe model, as for an ID token (section 11.2).
   A value that breaks its form, or that upstream does not have, is rejected with `recipe.invalid_selection`.
   A source filter is stated on a heading entry or on the assays of a `pubchem` selection, and on a query of a `chembl` selection.
   An `rcsb` selection takes none, and one that states a source filter is rejected in the same way.

Vectors: `selection-*`.

### 11.5 ChEMBL Queries

For each query the recipe declares a name, the query, an `_id` prefix, the key columns, the output columns with their types and roles, and the column that gives the publication year.
A query may also state a source filter, with the column that gives the source of a row.
It gives the query in one of two members: `sql` holds the query text, and `sql_file` holds the path of a file that holds the text.
It is recorded as section 9.12 lays out.

1. A query gives exactly one of `sql` and `sql_file`.
   The `sql` member of `content` is the query text exactly as supplied: the value of the recipe's `sql`, or the bytes of the file that `sql_file` names, decoded as UTF-8.
   A path never enters `content` (section 11.1).
   Bytes that are not well-formed UTF-8, and a file that starts with a byte-order mark, are rejected with `canonical.invalid_unicode` (section 2.2); a byte-order mark is never dropped.
   Nothing is trimmed, and line endings are not changed.
   A query that gives both members or neither, and a query whose text is empty, are rejected with `recipe.invalid_selection`.
2. Each declared column becomes a complete field object.
   Attributes the recipe omits take these defaults and are written out: `nullable: true`, `hashed: true`, `role: null`.
3. `columns` is sorted by `name`, `queries` by `name`, and `key` by column name.
   The order in which the recipe names its key columns is not kept.
4. A query declaration is rejected with `recipe.invalid_selection` when its name does not match `^[a-z][a-z0-9_]{0,63}$`, or when its `key` is empty or names a column twice.
   The same holds when a key column is not a declared column of type `int` or `string` with `nullable: false` and `hashed: true`, when `public_year` names a column that is not a declared `int` column, or when two queries share a name.
   A repeated key column is an error; it is not deduplicated.
   Declared columns that do not form a valid description are rejected with the codes of section 5.
5. A query may state a source filter, and it then names its `source_column` (section 9.12, `chembl` rule 8).
   The filter is normalized by section 11.4 rule 8.
   A query that states a filter and no `source_column`, or a `source_column` and no filter, is rejected with `recipe.invalid_selection`.
   So is a `source_column` that is not a declared column of type `int` with `hashed: true`.
   A query that states neither is recorded with a null `source_column` and with a filter whose two lists are null.

Vectors: `query-sql-*`, `query-key-*`, `query-public-year-*`, `query-names-repeated-rejected`, `query-name-invalid-rejected`, `query-sources-*`, `query-source-column-*`.

Example (informative; the TOML spelling is a proposal):

```toml
[[source]]
id = "chembl"
release = "37"

[source.select]
public = { before = 2021-10-01 }

[[source.select.query]]
name = "egfr_activities"
sql_file = "queries/egfr_activities.sql"
id_prefix = "chembl.activity"
key = ["activity_id"]
public_year = "year"
source_column = "src_id"
sources = { exclude = [37, 38] }
columns = [
  { name = "activity_id", type = "int", nullable = false },
  { name = "src_id", type = "int" },
  { name = "standard_relation", type = "string" },
  { name = "standard_value", type = "float64" },
  { name = "year", type = "int" },
]
```

## 12. Date Semantics

### 12.1 UTC

Every date in a lock and in a record is a calendar date in UTC.
A source timestamp is converted to UTC before its date is taken.
No rule uses a local time zone, and no rule reads the clock to produce a value in `content`.

1. A source timestamp names an instant only when it carries a time zone: `Z`, a numeric offset, or a zone that the source's own format defines.
   A timestamp with no time zone has no UTC date, and is rejected with `date.invalid`.
   An implementation MUST NOT read it as UTC or in a local zone, and MUST NOT let it end a run as an internal error.
   Where a source documents the zone of a field whose values carry none, the adapter's decision record says so and the adapter attaches that zone before this rule applies.
2. The date of a timestamp is the date of its instant in UTC.
   When that date is before 0001-01-01 or after 9999-12-31, the timestamp is rejected with `canonical.date_out_of_range`, even when its local date is in the calendar.
3. The date that a timestamp states, before any conversion, is a date of section 2.4.
   A timestamp that states another date, such as one in the year 0000, is malformed.
   It is rejected with `date.invalid`, even when its UTC date is in the calendar.
4. Where a timestamp is written in the form of RFC 3339, the letters `T` and `Z` may be in lowercase, as section 5.6 of RFC 3339 allows.
   No valid RFC 3339 timestamp is rejected for its letter case.
   A space in place of the `T` is not that form, and is rejected with `date.invalid`.

Vectors: `utc-day-*`.
Those vectors write a timestamp in RFC 3339 form, which is the vector file's choice; each adapter reads its source's own format.

### 12.2 Precision and Intervals

Every record has `_public_on` and `_public_precision`.
Together they stand for a half-open interval of days.

| `_public_precision` | `_public_on` MUST be | Interval |
| --- | --- | --- |
| `day` | That day | From that day up to, and not including, the next day |
| `month` | The first day of the month | From that day up to, and not including, the first day of the next month |
| `year` | January 1 of the year | From that day up to, and not including, January 1 of the next year |
| `unknown` | null | none |

`_public_on` is null exactly when the precision is `unknown`.
A record that breaks this table is rejected with `date.invalid`.
A source field with no value, such as a document with no publication year, gives `unknown`.

The end of an interval is exclusive: it is the day after the interval's last day.
For an interval that reaches December 31, 9999, that day is past the end of the calendar.
This is so for a `day` record of that date, a `month` record of December 9999, and a `year` record of 9999.
The end is then day 2,932,897 counted from 1970-01-01; the last `date32` value, 9999-12-31, is day 2,932,896.

1. An implementation holds the end of an interval as a day count and not as a `date32` value.
   It MUST NOT reject such a record with `canonical.date_out_of_range`: every day of the interval is in the calendar.
2. Where the end of an interval is shown, in a report or in the result of a vector, this one end is written `10000-01-01`.
   That text is not a date string (section 2.4).
   It never appears in a lock or in a record, and nothing parses it.

Vectors: `rec-precision-date-mismatch-rejected`, `rec-unknown-precision-rejected`.

### 12.3 Windows

A window is the half-open range of days from `since` up to, and not including, `before`.
An absent bound is unbounded on that side.
A window with no bound, or with `since` not earlier than `before`, is rejected with `date.invalid_window`.

For a record or selection unit with interval `I` and a window `W`, exactly one outcome holds:

| Outcome | Condition | Effect |
| --- | --- | --- |
| `pass` | Every day of `I` is in `W`. | Selected. |
| `undated` | There is no interval. | Not selected. Counted in `excluded.undated`. |
| `imprecise` | Some day of `I` is in `W` and some day is not. | Not selected. Counted in `excluded.imprecise`. |
| `outside` | No day of `I` is in `W`. | Not selected. Not counted. |

Consequences:

- `before = 2021-10-01` selects through September 30, 2021.
  Two windows of which one's `before` is the other's `since` never share a record: a record that passes one is `outside` the other.
  Two windows with the same `since`, or with the same `before`, can share records.
- `before` is a date string, so it is at most 9999-12-31, and no window that states `before` holds December 31, 9999.
  A record whose interval reaches that day passes only a window with no `before` (section 12.2).
- A record dated to the year 2021 does not pass a window that ends on 2021-10-01, passes one that ends on 2022-01-01, and passes on neither side of a split at 2021-10-01.
- A record with `day` precision is never `imprecise`.

Vectors: `win-year-straddles-end`, `win-year-fits`, `win-year-straddles-start`, `win-day-last-inside`, `win-day-on-before`, `win-day-on-since`, `win-month-fits`, `win-month-december`, `win-year-outside`, `win-undated`, `win-excluded-counts`, `win-year-9999-no-upper-bound`, `win-year-9999-upper-bound`, `win-day-9999-12-31`, `win-month-9999-12-no-upper-bound`, `win-no-bounds-rejected`, `win-empty-rejected`.

### 12.4 `closed`

`closed` says whether a selection window can gain members if the same recipe is locked again later.

1. `closed` is a boolean only when the pin's `kind` is `as_of` **and** the public date of the source's selection units is an accession date.
   The adapter declares that as `accession: true` on `_public_on` in the record set that holds one record per selection unit; for `rcsb` that record set is `entries`.
   In every other case it is null: for a `release` pin, for a `rolling` pin, and for a date that is not an accession date.
   Reports compute closure for those cases from `context`.
2. When it is a boolean: `closed` is true when `before` is not null and `before` is on or before the day after `as_of`.
   Otherwise, it is false.
   The pin's `as_of` is inclusive, which is why the bound is the day after.
3. A reader of a bare lock cannot see the `accession` flag.
   For an `as_of` pin it accepts null or the value of rule 2, and rejects the opposite boolean.

Vectors: `closed-before-as-of`, `closed-day-after-as-of`, `closed-two-days-after-as-of`, `closed-no-upper-bound`, `closed-rolling-pin`, `closed-release-pin`, `closed-not-accession`.

In those vectors `pin` and `window` hold only the members that this section reads.
They are fragments and not whole objects: `{"before": null}` alone is not a valid window (section 12.3).

### 12.5 Lower-Bound Dates

A date field with `bound: lower_bound` holds a date that the record was public **no earlier than**; the true first-public day may be later.
PubChem's Create Date is such a date.

1. Windows are evaluated on the recorded date in the same way for both bounds.
2. What a pass shows about the day a record was first public depends on the bound type of its date:

    | `bound` | For a window that states `since`, a pass shows | For a window that states `before`, a pass shows |
    | --- | --- | --- |
    | `exact` | That the record was first public on or after `since` | That the record was first public before `before` |
    | `lower_bound` | That the record was first public on or after `since`: the true day is no earlier than the recorded one, which is no earlier than `since` | Nothing: the true day may be on or after `before` |

    A bound that the window does not state supports no claim.
   A report that states a temporal claim MUST name the bound type of the date it used.

3. The bound is part of the schema description and so of `schema_sha256`.
   It is not repeated in the window object.

Vectors: `claim-*`.

## 13. Reading a Lock, and Versioning

### 13.1 Strict Reading

A lock is hostile input.
A reader MUST take these steps in this order and MUST stop at the first failure.

| Step | Check | On failure |
| --- | --- | --- |
| 1 | The file is at most 67,108,864 bytes (64 MiB). | `lock.too_large` |
| 2 | The bytes are well-formed UTF-8 and do not start with a byte-order mark (`0xEF 0xBB 0xBF`). | `lock.invalid_encoding` |
| 3 | The text is one JSON value under RFC 8259, with the restrictions below. | `lock.invalid_json` |
| 4 | The value is an object whose `lock_version` member is an integer. | `lock.invalid_structure` |
| | That integer is 1. | `lock.unsupported_version` |
| 5 | `content` and `licensing` are objects, and `snapshot_id` and `licensing_id` are present. | `lock.invalid_structure` |
| | `snapshot_id` is a string equal to `digest(JCS(content))`. A value that is not a string fails this check. | `lock.snapshot_id_mismatch` |
| | `licensing_id` is a string equal to `digest(JCS(licensing))`, likewise. | `lock.licensing_id_mismatch` |
| 6 | The whole document follows section 9, apart from the filename rules of section 9.6: the exact member sets, types, patterns, array order, and cross-field rules. | `lock.invalid_structure` |
| | The document follows the filename rules of section 9.6. | `lock.unsafe_name` |

Restrictions of step 3.
Each is checked on the text or on the parsed value before any later step:

1. No object has two members with the same key.
   Keys are compared after their escapes are decoded, so `"name"` and a spelling of the same key with an escaped letter are one key.
   This holds for every object of the text, at any depth.
2. The tokens `NaN`, `Infinity`, and `-Infinity` are not JSON and are rejected.
3. Every number token matches `0|[1-9][0-9]*` and is at most 2^53 - 1.
   A token with a minus sign, a fraction, or an exponent is rejected, even when its value is an integer.
   The token decides, and not a value that a parser makes of it.
   So `1e400` is rejected for its exponent and is never read as an infinity, and an integer of thousands of digits is rejected like any other integer above 2^53 - 1.
4. No string and no key holds a surrogate code point after escapes are decoded.
   An escaped high surrogate followed by an escaped low surrogate is one valid character.
5. Arrays and objects nest at most 32 deep.
   The top-level value is at depth 1, and only arrays and objects add a level: a string or number inside the 32nd level is allowed (section 2.6).
6. Only JSON whitespace may surround the value.
   A second value, a comment, or any other text is rejected.

The text of step 3 is the bytes of the file, decoded as UTF-8.
A reader MUST NOT read a lockfile in another encoding.
It does not detect one from a byte-order mark or from the pattern of the first bytes, as some JSON parsers do for UTF-16 and UTF-32.
So a file in UTF-16 fails the first step whose check its bytes break.
With either byte-order mark of UTF-16, `0xFF 0xFE` or `0xFE 0xFF`, the bytes are not well-formed UTF-8, and the file fails step 2.
Without one, the bytes of ASCII text in UTF-16 are well-formed UTF-8 in which every second byte is `0x00`.
The text then holds `U+0000` where JSON allows none, and the file fails step 3.

The outcome of each restriction depends on the text alone, however long a token is and however deep the text nests.
A reader MUST report `lock.invalid_json` for text that breaks one.
It MUST NOT fail in another way, such as on a limit of its own integer conversion or by exhausting its stack (section 2.6).

A reader MUST NOT use any value of the lock before step 5 has passed, other than to perform these steps.
It MUST NOT repair a lock: an unsorted array, an uppercase digest, or an unknown member is a rejection, never a silent fix.

When reading fails, provsnap exits with code 2 (usage or input error), except for `lock.snapshot_id_mismatch` and `lock.licensing_id_mismatch`, which are integrity failures with exit code 4 (section 1.6).

Vectors: `read-*`.

### 13.2 Unknown Sources and Transforms

A lock can name a source ID or a transform that the reader does not implement, for example one from a plugin that is not installed.

1. Steps 1 to 6 still apply.
   For an unknown source, `select.options` is checked only as an object that follows the general rules of section 9.1.
2. Such a lock is valid: both IDs can be checked, and stored tables can be verified against their roots.
3. The reader MUST refuse to plan a fetch for an unknown source, with `lock.unknown_source`, and MUST refuse to re-derive with an unknown transform or version, with `lock.unknown_transform`.
   Both are usage errors, and each names what is missing.

Vectors: `lock-unknown-source`, `lock-unknown-source-plan-refused`, `lock-derived-unknown-transform-version`, `lock-unknown-transform-re-derive-refused`.

### 13.3 Versioning

1. `lock_version` fixes the hashing scheme and the structure of the lock: every digest rule of sections 2 to 8 and 10, the type vocabulary of section 3.1, and the member set of every object in section 9.
   A change to any of them is a new lock version.
   That includes a change of hash algorithm.
2. Every released lock version stays readable and verifiable by every later provsnap release, forever.
   Only the current version is written.
   One golden lock per version stays in the test suite permanently.
3. A lock is never migrated.
   Rewriting a lock would change its IDs, which defeats citation.
4. A reader that meets an unknown `lock_version` rejects the lock (section 13.1) and does not guess.
5. The enumerations of this document grow by decision record, without a new lock version.
   They are the roles of section 5.3, the molecule types, the `missing` reasons, the verdict's reason codes, the record sets, file kinds, and heading types of the built-in sources, and the error conditions.
   A revision of this document adds members; it never removes one or changes what one means.
   So every lock and every table that was valid stays valid, with the same digests.
   A revision also never changes a default of section 11.4: a new record set, file kind, or heading type is opt-in, so an unchanged recipe keeps its `content` and its `snapshot_id`.
   A reader or a verifier that meets a member it does not know fails closed: it rejects the value as invalid (`schema.invalid_field` for a role, `lock.invalid_structure` inside a lock) and names the member.
6. These things also grow without a new lock version, because this document does not enumerate them: source IDs with their `options` and record sets; transform IDs and versions; license IDs; the registry.
7. Lock version 1 is a draft until provsnap 0.1.0 is released.
   Until then it changes only by an approved revision of this document, and no lock written under a draft is a released lock.
   It is frozen at that release, except for additions under rule 5.

## 14. Determinism

**Statement.**
`snapshot_id` is the SHA-256 of the RFC 8785 text of `content`.
`content` is a pure function of three things:

1. The normalized recipe (section 11): what the recipe states, with every default written out;
2. The upstream state the run observed: the bytes of the pinned artifacts, the records parsed from observed artifacts, and which requested IDs upstream did not return;
3. The IDs and versions of the transforms that ran.

For a `pubchem` selection, the upstream state also holds four things: PubChem's list of headings; its source table; the pinned version and revision of each assay; and the DSN of each assay that a source filter tests.
The source table gives the DSN of each source, and so the value of each annotation that a source filter tests.

`content`, and so `snapshot_id`, MUST NOT depend on any of the following:

- The time, the date, or the time zone of the run;
- The machine, the operating system, the processor architecture, or the locale;
- The versions of Python, pyarrow, or provsnap, or the Unicode version of the interpreter;
- The version of SQLite, for a query that uses only constructs whose result SQLite defines (the design of the query adapter names the constructs that are not);
- Batch size, page size, request order, concurrency, retries, or which fetch path served a record, beyond the transform ID that names the path;
- The byte layout of a response: member order, whitespace, compression, or a volatile field such as a query ID;
- The row order, file layout, or compression of a table;
- The order of sources in the recipe; the order, letter case, or duplicates of an ID list; the order of a query's key columns; or the path of any file;
- The order or the duplicates of any other list of a selection;
- The license registry, the license assigned to any record, or the verdict, with two exceptions: a `license_map` input that a derivation names (section 9.8), and a label restriction of a `pubchem` selection, which records its registry in `content` (section 9.12);
- Anything in `context`.

A default is therefore an input.
This document fixes the defaults of the built-in sources and freezes them for lock version 1 (section 11.4); another adapter's specification fixes its own.
A lock records every default it used, so a later change of a default cannot alter what an existing lock means.

`licensing_id` is a pure function of the license assigned to each record, the registry's version and bytes, and the verdict.
A registry correction changes `licensing_id` and leaves `snapshot_id` alone.

For a source whose tier is not `exact`, two runs can observe different upstream states and so get different IDs.
That is a statement about upstream, not a failure of determinism.

**Criteria.**
The claim is tested by three criteria.

1. **Replay.**
   A `lock` run fed from recorded inputs writes byte-identical `content` on every supported Python version and on the lowest-dependency environment.
   This is a gating test.
2. **Exact tier.**
   Two fresh stores that lock the same recipe against the same `exact` release get the same `snapshot_id`.
   This is a gating test against a local release, and one-time evidence against a live one.
3. **Non-exact tiers.**
   Two live runs within one upstream state get the same `snapshot_id`, or `diff` attributes every difference to named records.
   This is evidence for a review, not a gate.

## 15. Decisions This Draft Adds

This section lists every choice in this document that the project's design records do not spell out, and every place where the document meets them.
Each entry has one status:

- **Decision:** the design records do not settle the point.
  The entry gives what this document does and what else it could do.
- **Conflict:** this document cannot follow the design records to the letter, or departs from their wording.
- **Settled:** the design records already fix the point.
  The entry is here for traceability.
- **Open:** this document does not settle the point, and names where it should be settled.

An entry marked *Approved* has been approved as it is written.
Every decision and every conflict is marked *Approved*.
A settled entry needs no approval, and an open entry names where it will be settled.

| Status | Count | Entries |
| --- | --- | --- |
| Decision | 146 | 1, 3, 4, 6, 7, 8, 9, 11, 12, 13, 16, 17, 18, 19, 20, 21, 23, 24, 26, 27, 31, 32, 34, 36, 37, 39, 42, 43, 44, 46, 47, 48, 50, 51, 52, 53, 54, 56, 58, 59, 60, 61, 62, 63, 65, 67, 69, 70, 71, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108, 110, 111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 125, 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 164, 165, 166, 167, 168, 169, 175, 176, 178, 179, 184, 185, 186, 188, 189, 195, 196 |
| Conflict | 3 | 38, 68, 72 |
| Settled | 47 | 2, 5, 10, 14, 15, 22, 25, 28, 29, 30, 33, 35, 40, 41, 45, 49, 55, 57, 64, 66, 84, 109, 142, 143, 144, 145, 146, 147, 148, 149, 150, 170, 171, 172, 173, 174, 177, 180, 181, 182, 183, 187, 190, 191, 192, 193, 194 |
| Open | 0 | none |

Every entry keeps its number from one draft to the next.

### Encodings

1. *Decision.*
   *Approved.*
   **Error condition codes (section 1.5).**
   This draft names 40 stable codes and uses them in the vectors.
   Their exit codes are item 85.
   *Alternative:* fewer, coarser codes.
2. *Settled.*
   **No fractions, exponents, or negative numbers in a lock (sections 9.1, 13.1).**
   The design lists integers as the only numeric lock type, from 0 to 2^53 - 1.
   The reader enforces it on the text, so `1.0` is invalid where `1` is valid.
3. *Decision.*
   *Approved.*
   **ASCII object keys in a lock (section 9.1).**
   This makes key order plain byte order for both IDs.
   *Alternative:* allow any key and rely on UTF-16 order.
4. *Decision.*
   *Approved.*
   **Dates run from year 0001 to 9999 (section 2.4).**
   A `date32` outside that range is rejected.
   *Alternative:* an expanded-year form.

### Value Mapping

5. *Settled.*
   **Type names (section 3.1).**
   `bool`, `int`, `float64`, `string`, `date32`, and `list<T>`, from the design's table.
   The design gives integers of any width one rule, so they have one name, `int`.
6. *Decision.*
   *Approved.*
   **Lists (sections 3.1, 3.2).**
   One level deep; elements are never null; only Arrow `list`.
   The design does not say whether a list may hold nulls.
   *Alternatives:* map a null element to `null`; also allow `large_list`.
7. *Decision.*
   *Approved.*
   **Unhashed columns use the same vocabulary and value domain (sections 3.1, 3.2).**
   The design closes the mapping "for hashed columns".
   This draft applies it to every described column, so the schema description needs no second type notation and one validator serves all columns.
   *Alternative:* allow any Arrow type in an unhashed column.
8. *Decision.*
   *Approved.*
   **Conversion rules (section 3.3).**
   A design decision settles that every source is parsed into the declared type.
   This draft fixes how: the RFC 8259 number grammar for decimal text, round-to-nearest-even, integer to `float64` by the same rounding, never float to `int`, and never number to `string`.
   *Alternative:* leave the details to each adapter's decision record.
9. *Decision.*
   *Approved.*
   **A set-valued list is sorted and deduplicated by the adapter (section 3.2).**
   The design says "sorts"; this draft adds the order and the removal of duplicates.
10. *Settled.*
    **The record carrier is normative for the verifier (section 3.5).**
    The design makes JSON Lines the verifier's input.
    Draft 1 marked the carrier informative; the source wins.
    The details this draft adds are item 80.

### Record Hash

11. *Decision.*
    *Approved.*
    **Column names are at most 64 characters, and a leading underscore is reserved (section 4.1).**
    *Alternative:* no cap; allow adapter names that start with `_`.
12. *Decision.*
    *Approved.*
    **The `_id` grammar (section 4.2).**
    A prefix, a colon, and a local part of printable ASCII with no space; byte order; text components percent-encoded outside the RFC 3986 unreserved characters.
    **Consequence for PubChem annotations:** a PubChem annotation's `_id` includes the leaf heading, such as "Melting Point", which has a space.
    The M4 decision record must encode it; this draft requires percent-encoding.
    *Alternative:* allow spaces in an `_id`.
13. *Decision.*
    *Approved.*
    **The six provenance and license columns are outside the schema description (sections 4.1, 4.4, 5.1).**
    *Ambiguity.*
    The design says provenance and license columns are `hashed: false` and that "the flag is part of the schema hash", which can be read as listing them in every description.
    This draft fixes them as unhashed by rule and leaves them out, so that six constant entries do not enter every schema hash, and so that the form of `_artifact` can still be decided.
    *Alternative:* list all nine reserved columns in every description.
14. *Settled.*
    **The form of `_source`, `_release`, `_artifact`, and `_license_rule`.**
    No digest covers them, so this specification leaves them outside lock digests.
    ADR 0086 fixes their Arrow types in stored tables (`string`, `string`, `list<string>`, and `list<string>`).
15. *Settled.*
    **`_record_sha256` is a digest string with its prefix (sections 4.1, 6.3).**
    The design gives every digest one written form.
    It appears in that form inside each leaf.

### Schema

16. *Decision.*
    *Approved.*
    **Field member names and presence (section 5.2).**
    `name`, `type`, `nullable`, `hashed`, and `role` are always present, with `role: null` for no role.
    Role-specific members are present only for their role.
    *Alternative:* every member always present, with nulls.
17. *Decision.*
    *Approved.*
    **`unit` and `method` are free-form, nonempty strings (section 5.2).**
    `"1"` stands for a dimensionless quantity.
    *Alternative:* require UCUM codes for `unit`.
18. *Decision.*
    *Approved.*
    **`date.public` carries an `accession` flag (section 5.2).**
    The design settles `basis` and `bound`.
    The design makes `closed` depend on whether the date "is its accession date", which needs a flag a machine can read; the flag is this draft's.
    *Alternative:* a closed vocabulary for `basis` in place of the flag.
19. *Decision.*
    *Approved.*
    **One new role, `sequence.polymer`, and two pointers on the digest field (sections 5.2 to 5.4).**
    *Ambiguity.*
    The plan's roles are `sequence.protein`, `sequence.nucleotide`, and `sequence.digest`.
    The PDB's `polymer_entities` mixes molecule types in one column, and the design requires "a sequence column and a molecule type beside" a digest without saying how they are found.
    This draft adds one role for a mixed column, and `digest_of` and `molecule_type_column` on the digest field.
    With the fixed core names of section 7.3 the two pointers are constants.
    *Alternatives:* drop the pointers and rely on the fixed names; leave a mixed column without a role; add a role for the molecule-type column; split the record set by molecule type.
20. *Decision.*
    *Approved.*
    **Allowed types per role (section 5.3).**
    For example, `ref` and `taxon` may be lists, and `property` may be `int`, `float64`, or `string`.
21. *Decision.*
    *Approved.*
    **Role rules that bind values (section 5.4, rules 6 to 11).**
    A stored sequence digest must equal the digest of its sequence column, a `structure.file` value is the file's `content_sha256` as a digest string, a list of taxon IDs is sorted, and so on.
    *Alternative:* treat these as adapter tests only.

### Roots

22. *Settled.*
    **Leaf arrays (sections 6.3, 6.4).**
    Exactly two elements, `[_id, _record_sha256]` and `[_id, _license]`, in that order, as the design writes them.
23. *Decision.*
    *Approved.*
    **The record-set digest's member names (section 6.5).**
    `root_sha256`, `schema_sha256`, `license_root_sha256`.
    The digest is not stored in the lock.
    *Alternative:* store it in `context`.

### Sequences

24. *Decision.*
    *Approved.*
    **An empty sequence is rejected (section 7.1).**
    *Alternative:* hash zero bytes.
25. *Settled.*
    **What a writer does with a record whose sequence is rejected (section 7.1).**
    A writer fails the run in 0.1 without substituting a value (ADR 0093, ADR 0099).
26. *Decision.*
    *Approved.*
    **In the core shape, `sequence_sha256` is hashed and `length` is not (section 7.3).**
    Draft 1 left this to each adapter.
    The digest is hashed so that a change to it after the lock is detected; `length` is computed by provsnap, and the design keeps computed numbers out of the hash.
    *Alternative:* leave the digest unhashed, as a value derived from a hashed column.

### Artifacts

27. *Decision.*
    *Approved.*
    **Gzip is detected by the bytes `0x1F 0x8B` (section 8.2).**
    `content_sha256` is then a function of the bytes alone, with no extra lock field.
    A file that starts with those two bytes and is not valid gzip cannot be pinned.
    *Alternatives:* an `encoding` member on each artifact; detection by file name.
28. *Settled.*
    **Strictness of gzip decoding (section 8.3).**
    Every member is decoded, and truncation and trailing data fail.
    This draft adds the details those sources imply: the header checksum is verified when present, reserved flags and unknown methods are rejected, zero padding is trailing data, and one code covers every failure.
29. *Settled.*
    **Artifact entries have `source`, `name`, and `content_sha256` only (section 9.6).**
    This is the approved sketch: no size, and no license, which the design moves out of `content`.
30. *Settled.*
    **The plan's per-artifact `license` has no place in lock version 1.**
    Lock version 1 has no `licensing.artifacts` member; ADR 0098 gates bundled blobs through the license decisions of the record sets that reference them.
31. *Decision.*
    *Approved.*
    **Which pinned artifacts are listed (sections 9.6, 9.8).**
    *Ambiguity.*
    The design says only pinned artifacts appear in `content`; it does not say that all of them do.
    This draft lists exactly those that a record set names as an input, and section 9.6 now states the rule normatively: a file that a record set only describes, through a `structure.file` column, is not an input and is listed nowhere.
    The `files` record set of `rcsb` therefore has an empty `derived_from`.
    A lock of 100,000 entries would otherwise carry 100,000 artifact entries.
    *Alternative:* list every pinned file.

### Lock Structure

32. *Decision.*
    *Approved.*
    **`content.version` (section 9.2).**
    The plan offers two options.
    This draft puts the recipe version beside the name, so both are part of the snapshot ID.
    *Alternative:* keep the version in `context`.
33. *Settled.*
    **Every array is sorted (section 9.1).**
    Draft 1 kept the recipe's order for a query's `key`.
    Draft 2 sorts `key` and lets the `_id` components follow the sorted order, so no array of this document is an exception.
    The arrays that other specifications define are item 68.
34. *Decision.*
    *Approved.*
    **One entry per source ID (sections 9.3, 11.1).**
    A recipe cannot name a source twice.
    *Alternative:* allow it, with a second key.
35. *Settled.*
    **The pin keeps both the stated `as_of` and the resolved release (section 9.3).**
    Dates the recipe states stay, and `content` records the resolved release; the sketch shows both.
    Two recipes whose `as_of` dates resolve to one release therefore have different snapshot IDs.
    The `kind` member and the three members that are always present are this draft's shape for it.
36. *Decision.*
    *Approved.*
    **`select` has five uniform members, and adapter-specific ones sit in `options` (sections 9.4, 9.12).**
    The sketch puts `files` directly in `select`.
    This draft separates what every adapter shares from what one adapter owns, so that a plugin adapter needs no change to the core model.
    *Alternative:* flat members per source.
37. *Decision.*
    *Approved.*
    **`missing` reasons (section 9.4).**
    `removed` is the design's; `not_found` and `after_pin` are this draft's; `outside_window` is item 38.
    *Alternative:* one more code for IDs that are deposited but not public.
38. *Conflict.*
    *Approved.*
    **IDs that the window excludes are listed in `missing` (sections 9.4, 9.5).**
    The design says two things that disagree.
    Its definition of `missing` is "a `missing` list of requested IDs that upstream did not return, each with a reason code".
    Its criterion is "every requested ID is either a record or listed as missing".
    With an ID list and a window, upstream returns an ID whose record is dated outside the window: by the definition it is not `missing`, and by the criterion it must be.
    Draft 1 followed the definition.
    Drafts 2 and 3 follow the criterion, which is the default the reviews asked for: such an ID is listed with the reason `outside_window`.
    *Alternative:* follow the definition, leave these IDs out of `missing`, and add an `outside` count to `excluded`.
    That keeps a lock small when a window excludes most of a long ID list: with 100,000 requested IDs and a narrow window, `missing` can hold most of them.
39. *Decision.*
    *Approved.*
    **The window (section 9.5).**
    `role` is fixed to `date.public`.
    The counts are over selection units.
    `imprecise` means the interval straddles a bound; a coarse date wholly outside the window is not counted.
    *Alternative:* count every non-day-precision unit that fails.
40. *Settled.*
    **Three selection features in lock version 1.**
    (a) Selecting RCSB entries by a Search API query waits for 0.2 (ADR 0101).
    (b) PubChem's full-record flag is `all_headings` from entry 158.
    (c) PubChem's `fetch` option is not recorded in `select.options`; the fetch path appears in `transform.id` and both paths yield the same data root (ADR 0035, ADR 0095).
41. *Settled.*
    **The ChEMBL query record (sections 9.12, 11.5).**
    A name, the key columns, each output column's type and role, the column that gives the publication year, and the SQL text recorded verbatim.
    What this draft adds to that is item 73.
42. *Decision.*
    *Approved.*
    **Record-set entry members (section 9.7).**
    The values of `inputs` are `listed` and `observed`.
    The sketch shows only `observed`.
43. *Decision.*
    *Approved.*
    **A derived record set inherits the weakest tier of its inputs (section 9.7).**
    *Alternative:* null for derived record sets.
44. *Decision.*
    *Approved.*
    **A derived lock has no `sources` and no `artifacts` (section 9.8).**
    It names its parent by snapshot ID and needs the parent lock to be rebuilt.
    *Alternative:* copy the parent's sources into the derived lock.
45. *Settled.*
    **The two derivations of 0.1 (section 9.8).**
    A license filter and a date window, both exact, with typed inputs, and with the license root as a typed input of the license filter.
    What this draft adds is items 75 and 76.
46. *Decision.*
    *Approved.*
    **Decimal parameters are strings (section 9.8).**
    This follows from item 2.
47. *Decision.*
    *Approved.*
    **`licensing.registry.sha256` covers the registry file's bytes (section 9.9).**
    A change to a comment in the file changes `licensing_id`.
    *Alternative:* hash the canonical JSON of the parsed registry.
48. *Decision.*
    *Approved.*
    **License counts (section 9.9).**
    Only licenses that occur, each with a count of at least 1.
    One license ID per record; no license expressions.
49. *Settled.*
    **The verdict's `commercial_use` and `share_alike` have three states (section 9.10).**
    The sketch shows a boolean for `share_alike`.
    The design makes license facts three-state with no default, and it wins: a boolean `false` for a set with unverified records would read as permission.
    The names of the states are item 72.
50. *Decision.*
    *Approved.*
    **The verdict function (section 9.10).**
    The reason codes, their two classes, and the rules for `commercial_use` and `share_alike`.
    The design requires a reviewed table of expected verdicts; this section is what that table must agree with.
    The stored verdict is for redistribution of the merged set.
    Which share-alike licenses are compatible is registry data.
    *Alternative:* move the function to a separate licensing specification.
51. *Decision.*
    *Approved.*
    **`licensing` does not cover `snapshot_id` (section 10.2).**
    *Alternative:* add the snapshot ID to `licensing`, so that a license assessment cannot be moved to another lock with the same record-set names.
52. *Decision.*
    *Approved.*
    **`context` (section 9.11).**
    This draft adds `adapters`, `retrievals` with times and an observed state marker, and `sqlite` in `environment`.
    Timestamps have second precision and end in `Z`.
53. *Decision.*
    *Approved.*
    **Grammars and length limits (section 9).**
    Source IDs, record-set names, release identifiers, the recipe version, license IDs, artifact names, selection IDs, and transform IDs each get a pattern and a maximum length.
    The recipe name's pattern is the design's.
    *Alternative:* looser patterns.
54. *Decision.*
    *Approved.*
    **The lockfile's layout is not canonical (section 9.1).**
    Any JSON layout that parses to the same values is the same lock.
    The suggested layout is informative.
    *Alternative:* require the file itself to be canonical JSON.

### Normalization and Dates

55. *Settled.*
    **Accepted ID forms (section 11.2).**
    IDs are canonicalized, so that order, letter case, and duplicates do not matter, and a four-character PDB ID becomes its extended form.
    This draft adds the details: a four-character ID may start with any digit, a CID may carry leading zeros, tokens are matched whole, and a reader checks that the IDs of `rcsb` and `pubchem` selections are canonical.
56. *Decision.*
    *Approved.*
    **Release identifiers (sections 9.3, 11.3).**
    The grammar, and the canonical forms for `rcsb` and `chembl`.
57. *Settled.*
    **`as_of` must not be later than the newest release's date (section 11.3).**
    An `as_of` that falls between two releases is accepted and resolves to the earlier one.
58. *Decision.*
    *Approved.*
    **`closed` is false for a window with no upper bound (section 12.4).**
59. *Decision.*
    *Approved.*
    **The bound type is not repeated in the window object (section 12.5).**
    A reader of a bare lock cannot see that a window ran on lower-bound dates.
    *Alternative:* add `bound` to the window object.
60. *Decision.*
    *Approved.*
    **Defaults are written out (sections 11.1, 14).**
    A value the recipe omits is recorded with its default, so that a later change of a default cannot change what an old lock means.
    Section 14 now names defaults as part of the first input of `content`.
    *Alternative:* record only what the recipe states.
61. *Decision.*
    *Approved.*
    **A TOML date-time is rejected where a date is expected (section 11.4).**
    The design covers local dates only.
    *Alternative:* accept a date-time and take its UTC date.

### Reading and Versioning

62. *Decision.*
    *Approved.*
    **Caps (section 13.1).**
    64 MiB and a nesting depth of 32.
    The design names the caps without values.
63. *Decision.*
    *Approved.*
    **`licensing_id` is checked with `snapshot_id` (section 13.1).**
    The design names only the snapshot ID.
64. *Settled.*
    **The order of checks (section 13.1).**
    Size, encoding, strict parse, the ID check, then model validation; an unknown version is a usage error.
    This draft adds that a `lock_version` that is not an integer is a structure error.
65. *Decision.*
    *Approved.*
    **How the vocabularies of this document grow (section 13.3).**
    Draft 1 went beyond the design: it made every addition to a closed vocabulary a new lock version, so that the role the plan intends for 0.2 would have meant lock version 2.
    The design fixes only the hashing scheme by `lock_version`, and the plan says the role vocabulary "grows by decision record".
    The two options: **(A)** an added role, or other enumeration member, is a new lock version; an old reader then reports an unsupported version.
    **(B)** enumerations grow by decision record within lock version 1; old locks and tables stay valid with the same digests, and a version 1 reader that meets a member it does not know rejects that value and names it.
    **This draft recommends B** and section 13.3 is written that way, because it follows both sources and keeps `lock_version` for what changes a digest or the structure.
    Under B the defaults of section 11.4 are frozen, so that growth never changes the ID of an unchanged recipe.
    Under A the text of rule 5 would instead say that any addition is a new lock version.
66. *Settled.*
    **A lock with an unknown source or transform is valid but not usable (section 13.2).**
    A release re-derives only the transform versions it ships, and an unknown transform is refused, never guessed.
    This draft adds the two codes for the refusal.

### Vectors

67. *Decision.*
    *Approved.*
    **The vector file format (Appendix A).**
    Members beyond those the design names: `rejected`, `error`, `detail`, `same_as`, `differs_from`, and per-topic extras.
    Vectors for rules that give a decision hash a small result value whose shape the file defines.

### Added in Draft 2

68. *Conflict.*
    *Approved.*
    **Arrays that other specifications define (section 9.1).**
    The design wants every array in `content` sorted by a key that the specification names.
    Inside the `options` of a source or the `params` of a transform that this document does not define, this document cannot name the key.
    Draft 2 states the rule normatively as far as it can.
    Arrays of strings and of integers are sorted and checked by every reader.
    An array of objects is sorted by a key that the adapter's or transform's specification names, which a reader without that specification cannot check.
    No other kind of array is allowed.
    *Alternative:* forbid arrays of objects there, so that the rule holds without exception.
69. *Decision.*
    *Approved.*
    **Which record sets a derived lock carries (section 9.8).**
    A lock derived by `provsnap.window` or `provsnap.license_filter` has one parent, one record set for each derived record set of the parent with the same name, and one `transform` object for all of them.
    By default it derives all parent record sets, or else a caller-chosen nonempty subset, and an emptied record set stays.
    *Alternative:* require every parent record set even when the caller asked to filter only one, or drop record sets that become empty.
70. *Decision.*
    *Approved.*
    **A derived lock inherits licenses and the registry (section 9.8).**
    Each record keeps its parent's `_license` and `_license_rule`, and `licensing.registry` equals the parent's, unless a transform's specification says it reassesses.
    *Alternative:* assess every derived lock under the registry current at derivation time, which would make a derived lock's licenses differ from its parent's for the same record.
71. *Decision.*
    *Approved.*
    **`name` and `version` of a derived lock (section 9.8).**
    With one parent they are the parent's unless the caller states others.
    With two or more parents the caller must state both.
    *Alternative:* a rule that builds a name from the parents' names.
72. *Conflict.*
    *Approved.*
    **The names of license facts and of their states (section 9.10).**
    The design names the three states `allowed`, `forbidden`, and `unknown`.
    This draft uses them for the two permissions, `redistribution` and `commercial_use`.
    For the two obligations, `share_alike` and `attribution`, it uses `required`, `not_required`, and `unknown`, because "share-alike: allowed" does not say whether the obligation applies.
    The substance of the design is kept: three states and no default.
    The four fact names are the plan's registry keys.
    *Alternative:* the design's three words for all four facts.
73. *Decision.*
    *Approved.*
    **What this draft adds to the ChEMBL query record (sections 9.12, 11.5).**
    (a) `id_prefix` is declared, because a query named by a user has no mechanical singular form, and because two recipes that return the same ChEMBL rows should give the same `_id` values.
    (b) The `_id` of a row is the prefix and the key values joined by `/`, in the sorted order of the key column names.
    (c) The `_public_on` field of every query record set is fixed: the basis text "publication year of the source document", `bound: lower_bound`, and `accession: false`.
    Draft 1 had `exact`; a record enters ChEMBL after its paper, so the year is a lower bound.
    (d) No line-ending normalization of the SQL text.
    (e) The TOML spelling in section 11.5 is a proposal.
    *Alternatives:* derive the prefix from the query name; normalize line endings.
74. *Decision.*
    *Approved.*
    **A record set with observed and pinned inputs (section 9.8).**
    The design settles that `observed` goes with an empty `derived_from`; draft 1 allowed a nonempty list, and the source wins.
    This draft adds the rule for a mix: the record set is `observed`, and its pinned inputs are recorded only in the retrieval manifest.
    No record set of 0.1 has such a mix.
    *Alternative:* a third value of `inputs` for a mix.
75. *Decision.*
    *Approved.*
    **`excluded` on a record-set entry (sections 9.7, 9.8).**
    The member is not in the sketch.
    It is an object exactly when `transform.id` is `provsnap.window`, for every version of that transform, so that a reader can check its presence without knowing a later version.
    *Alternative:* tie it to version 1 only, or leave the counts out of the lock.
76. *Decision.*
    *Approved.*
    **The identifiers and parameters of the two derivations (section 9.8).**
    `provsnap.window` and `provsnap.license_filter`, version 1, with the parameter shapes of the table.
    A derive window tests each record's own date, so undated records, such as PubChem annotations, never pass one; a selection window tests selection units.
    *Alternative:* define the transforms in the M5 specification.
77. *Decision.*
    *Approved.*
    **Defaults of the built-in sources (section 11.4).**
    `mmcif` as the default file kind is the design's.
    The rest is this draft's: an `rcsb` selection that states no record sets has `entries`, `ligands`, and `polymer_entities`, and `files` when kinds are stated; a `pubchem` selection has `compounds`, and `annotations` when headings are stated.
    The default lists are frozen for lock version 1, so that a revision which adds a record set or a file kind cannot change the ID of an unchanged recipe.
    *Alternative:* no default record sets, so that a recipe must always state them.
    Draft 10 replaces the `pubchem` defaults of this entry with those of item 152.
78. *Decision.*
    *Approved.*
    **Nested payloads (section 3.4).**
    Duplicate keys are rejected, and every number becomes a binary64 value, so large integers and trailing zeros are not preserved inside a payload.
    *Alternative:* keep number tokens as text, which RFC 8785 does not allow.
79. *Decision.*
    *Approved.*
    **The core shape of a sequence record set (section 7.3).**
    The column names are settled by the plan's "one shape" and by the design (`taxon_ids`, a sorted list).
    This draft adds: exactly one digest field; nullability and the `hashed` flags; `length` as the count of normalized letters, checked per record.
80. *Decision.*
    *Approved.*
    **Details of the record carrier (section 3.5).**
    One object per line with a final linefeed; `_license` is a required member; the other reserved columns are optional and ignored; a number token is read by the column's type, so `1.80` and `1.8` are one value.
81. *Decision.*
    *Approved.*
    **A byte-order mark is rejected at the start of a whole text input, and never in a string value (sections 2.2, 11.5).**
    A file that a recipe names, a carrier line, a response body, or a lockfile that starts with the mark is rejected; the mark is never dropped, because dropping it would make two different files give one `snapshot_id`.
    A string value that begins with `U+FEFF` is hashed as received, like any other value.
    *Alternative:* drop the mark silently from whole inputs.
82. *Decision.*
    *Approved.*
    **Details of `outside_window` (section 9.4).**
    It covers the three outcomes `outside`, `imprecise`, and `undated`; the reasons that say what upstream answered take precedence; a reader checks that it appears only with an ID list and a window, and at least as often as the two `excluded` counts together.
    *Alternative:* one reason per outcome.
83. *Decision.*
    *Approved.*
    **A reader checks the verdict's fields against its reason codes (section 9.10).**
    `commercial_use` and `share_alike` must follow from the codes, and the two combined codes require their parts.
84. *Settled.*
    **Sequence record sets from a ChEMBL query.**
    Declared ChEMBL query record sets carry their SQL columns plus the three standard fields in lock version 1; computed sequence digest columns from ChEMBL queries wait for 0.2 (ADR 0099, ADR 0101).

### Added in Draft 4

Entries 85 to 99 answer the issues that the implementers of draft 3 and the review of the independent verifier raised.

85. *Decision.*
    *Approved.*
    **Exit codes follow the condition and the origin of the input (section 1.6).**
    Some conditions have one exit code, and section 1.6 lists them.
    The others are data conditions: 2 when the rejected input is the user's, 6 when it was fetched from upstream in this run, and 4 when it is bytes that a lock pins.
    The reason is the design's table of exit codes and its table of outcomes.
    In them, a blob in the store that fails to decode is an integrity failure, a response that fails to parse is an upstream failure, and neither is the user's error.
    *Alternative, which the first product implementation chose:* one exit code per condition, with 2 for every data condition and 6 for `artifact.gzip_invalid`.
    It is simpler, but `verify` would then report a corrupt blob as an upstream failure, and a malformed response as a usage error.
86. *Decision.*
    *Approved.*
    **Framing of a carrier file (section 3.5).**
    A missing final linefeed and an empty line are rejected with `canonical.type_mismatch`; whitespace around the object on a line is allowed.
    *Alternative:* a code of its own for framing.
87. *Decision.*
    *Approved.*
    **A reader checks that `rcsb.files` is `observed` (section 9.12).**
    This turns the rule of section 9.6 into a check for the one record set of 0.1 that describes files.
    *Alternative:* leave it to the adapter's tests.
88. *Decision.*
    *Approved.*
    **An empty list of file kinds or headings is the same as none stated (section 11.4).**
    An empty list of record sets is rejected.
    *Alternative:* reject every empty list.
89. *Decision.*
    *Approved.*
    **Releases in the pin rule (section 11.3).**
    A stated release that upstream does not list is rejected with `recipe.invalid_pin`.
    When two releases share a date, the one whose identifier sorts last in byte order is the newer.
    *Alternatives:* leave an unknown release to fail at fetch time as an upstream failure; reject two releases on one date.
90. *Decision.*
    *Approved.*
    **An ID that an answer leaves out is `not_found` (section 9.4).**
    A failed request is not an answer and writes no lock.
    *Alternative:* a reason of its own for an ID that upstream did not mention.
91. *Decision.*
    *Approved.*
    **Errors in a query declaration (section 11.5).**
    A repeated key column, an unfit key column, an unfit `public_year`, and a repeated query name are rejected with `recipe.invalid_selection`.
    A repeated key column is not deduplicated, because in a declaration a repeat is more likely a mistake than a harmless duplicate.
    *Alternative:* deduplicate the key, as ID lists are.
92. *Decision.*
    *Approved.*
    **A verifier checks the records of a query record set (section 9.12).**
    The `_id` and the public date must follow from the record's own columns; a record that disagrees is a `record.invalid_value`.
    *Alternative:* leave this to the adapter's tests.
93. *Decision.*
    *Approved.*
    **A byte-order mark and a nested payload (section 3.4).**
    A payload that is a whole response body is a whole text input, so the mark is a `canonical.invalid_unicode`.
    Payload text from inside a larger value that begins with `U+FEFF` is not JSON, so it is a `canonical.type_mismatch`.
    *Alternative:* `canonical.type_mismatch` for both, as the independent verifier read draft 3.
94. *Decision.*
    *Approved.*
    **One code for a wrong record hash or license in an index (section 6.1).**
    A `_record_sha256` that is not a digest string, and a `_license` that is not a license ID, are `record.invalid_value` whatever the wrong value is, as for `_license` on a carrier line.
    *Alternative:* treat both as non-null string columns under section 3.2, so that a null is `canonical.null_not_allowed` and a number `canonical.type_mismatch`.
95. *Decision.*
    *Approved.*
    **A source list is converted element by element (section 3.3).**
    Each element follows the rule for the item type, and a null element is rejected.
    Draft 3 had no row for lists, and the product already did this.
    *Alternative:* none that keeps `list<T>` consistent with `T`.
96. *Decision.*
    *Approved.*
    **The `record` members of the vector file are inputs of the record hash (section 3.5).**
    They may lack `_license`; only carrier lines and carrier files must hold it.
    *Alternative:* add `_license` to every `record` member.
97. *Decision.*
    *Approved.*
    **A nesting limit for all JSON text (section 2.6).**
    32 levels, as for a lock.
    Outside a lockfile the code is the new `canonical.nesting_too_deep`.
    The design requires a depth cap for locks only; this extends it to nested payloads, carrier lines, and schema descriptions, so that hostile upstream bytes cannot end a run in an internal error.
    *Alternative:* a separate limit for payloads.
98. *Decision.*
    *Approved.*
    **`context.adapters[].id` and `context.retrievals[].source` are source IDs (section 9.11).**
    They match the pattern of section 9.3.
    Draft 3 gave no pattern, and the two implementations read it differently.
    *Alternative:* any printable token with no space.
99. *Decision.*
    *Approved.*
    **A PubChem heading is a nonempty string (sections 9.12, 11.4).**
    An empty heading is rejected in a lock and in a recipe.
    *Alternative:* accept it and let upstream answer.

### Added in Draft 5

100. *Decision.*
     *Approved.*
     **Any name of a list's item field is accepted (section 3.1).**
     The name is ignored whatever it is, including a name with spaces or punctuation and the empty name.
     Drafts 1 to 4 said "ignored" and named `item` and `element`; the vector generator and the independent verifier read those as the only names allowed, and the product read the rule as written.
     *Alternative:* allow only `item` and `element`, which would reject tables that other writers produce.
101. *Decision.*
     *Approved.*
     **A schema member of the wrong JSON type is `schema.invalid_field` (section 5.2).**
     This covers `digest_of` and `molecule_type_column`: a value that is not a string is an invalid field, and a string that names no fitting column breaks a role rule.
     Draft 4 stated the rule for members in general; draft 5 names the two pointers, for which the vector generator reported `schema.role_rule`.
     *Alternative:* `schema.role_rule` for every fault of a pointer.
102. *Decision.*
     *Approved.*
     **A carrier line that is JSON but not an object is `record.column_mismatch` (section 3.5).**
     An array, a string, a number, a boolean, or `null` holds none of the members of a record, so it has the condition of a missing member.
     The independent verifier and the vector generator reported this already; the product reported `canonical.type_mismatch` and changes.
     *Alternative:* `canonical.type_mismatch`, on the reading that the line has the wrong JSON type.

### Added in Draft 6

Entries 103 to 122 answer the issues that the second wave of implementations raised: dates, licensing, and diff (103 to 116), and the recipe and lock models (117 to 122).

103. *Decision.*
     *Approved.*
     **A lock that lists a reserved license ID carries `unverified` (section 9.10 rule 5).**
     A reader rejects a lock whose `licenses` hold a reserved ID while its verdict lacks the code, so no lock with an unverified record can claim `ok`.
     Draft 5 let a reader check the verdict only against its own codes.
     The product already enforces this.
     *Alternative:* leave it to the engine that writes the lock, and let a reader accept the claim.
104. *Decision.*
     *Approved.*
     **Where letter case matters in a license ID (section 9.9 rule 4).**
     The reserved IDs are recognized in any letter case, and a registry may not hold two IDs that differ only in case.
     Both use ASCII lowercasing.
     Everywhere else an ID is compared as bytes, so a case variant of a registry's ID is absent from the registry and unverified.
     *Alternative:* compare every license ID without regard to case, as SPDX does; that would give a case variant the facts of the registry's ID, and would make two `licenses` keys of one lock stand for one license.
105. *Decision.*
     *Approved.*
     **How a record gets its license is part of this document (section 9.9 rules 5, 6, and 8).**
     A rule gives one expected value for every key column of its record set.
     A record has one or more keys.
     Every key must match a rule, and all matched rules must name one license; otherwise the record is unverified, or in conflict when two matched rules disagree.
     A conflict is reported before an unmatched key.
     A record set with no key column has one rule for all its records.
     Drafts 1 to 5 left this to the registry.
     *Alternative:* keep it outside lock version 1, and let `_license` depend on an unspecified procedure.
106. *Decision.*
     *Approved.*
     **Trimming in rule matching (section 9.9 rule 7).**
     Only the six ASCII whitespace characters of section 7.1 are trimmed, and only at the ends.
     Null and the empty string are different values in matching.
     The design says "after trimming whitespace" and no more.
     *Alternative:* trim what Unicode calls whitespace, which would make a match depend on a Unicode table.
107. *Decision.*
     *Approved.*
     **The overlap test is wider than matching (section 9.9 rule 9).**
     Two rules that differ only in null against the empty string or whitespace are rejected as overlapping, although no key can match both.
     This is the conservative reading: such a pair is more likely a mistake than a distinction that its author intended.
     *Alternative:* reject only rules that the matching rule cannot tell apart.
108. *Decision.*
     *Approved.*
     **Lock version 1 has one mode (section 9.10 rule 6).**
     The stored verdict is for redistribution of the whole set as one merged dataset.
     The design speaks of "the requested mode" and names no modes.
     *Recommendation:* one mode in version 1.
     *Alternative:* several modes, such as redistribution and internal use, each with its own verdict; the lock would need a member for each, which is a new lock version.
109. *Settled.*
     **The registry's file format (section 9.9 rule 10).**
     ADR 0091 and `provsnap._core.licensing` fix the TOML registry schema, including HTTPS `statement_url` values and `YYYY-MM-DD` `checked_on` dates.
110. *Decision.*
     *Approved.*
     **A condition for an invalid registry (sections 1.5, 1.6, 9.9).**
     `registry.invalid` is a data condition.
     The product already uses this code.
     *Alternative:* leave registry errors outside the conditions of this document.
111. *Decision.*
     *Approved.*
     **The end of an interval that reaches the end of the calendar (section 12.2).**
     It is the day count 2,932,897, held as a count and never as a `date32` value, and it is written `10000-01-01` where it is shown.
     *Alternative:* show an interval by its last day, so that no text outside the calendar is needed; that would change the result form of every window vector.
112. *Decision.*
     *Approved.*
     **Timestamps without a time zone, and UTC dates outside the calendar (section 12.1).**
     The first is `date.invalid`; the second is `canonical.date_out_of_range`.
     *Alternative:* read a timestamp with no zone as UTC, which guesses.
113. *Decision.*
     *Approved.*
     **What a pass shows for `since` (section 12.5 rule 2).**
     For a lower-bound date a pass supports the claim about `since` and no claim about `before`.
     A bound that the window does not state supports no claim.
     *Alternative:* say nothing about `since`, as draft 5 did.
114. *Decision.*
     *Approved.*
     **A stored index is in order, and a condition of its own says when it is not (section 6.1 rule 5).**
     `index.unsorted` for a row out of order; `record.duplicate_id` for a repeat.
     A root is still defined over rows in any order.
     The first diff implementation used `record.invalid_value` for a row out of order.
     *Alternative:* keep `record.invalid_value`, which names no value that is wrong.
115. *Decision.*
     *Approved.*
     **A condition for an index that disagrees with its lock (section 6.1 rule 6).**
     `index.lock_mismatch`, with the fixed exit code 4.
     *Alternative:* report it without a condition of this document, as an integrity failure of the product alone.
116. *Decision.*
     *Approved.*
     **The result of a diff is recorded and not specified (Appendix G).**
     No digest covers it.
     The appendix lists the categories and their precedence: schema, then data, then license.
     *Alternative:* specify the result types normatively, with vectors.
117. *Decision.*
     *Approved.*
     **A condition for a recipe that cannot be read as one (sections 1.5, 11.1 rule 7).**
     `recipe.invalid_structure`, exit code 2: the file is not TOML, or it does not fit the recipe model.
     The product already uses this code.
     *Alternative:* reuse `recipe.invalid_selection` for every fault of a recipe.
118. *Decision.*
     *Approved.*
     **A recipe file with a byte-order mark, or not in UTF-8 (sections 2.2, 11.1 rule 7).**
     `canonical.invalid_unicode`, as for every other whole text input but a lockfile.
     *Alternative:* `recipe.invalid_structure`, on the reading that such a file is not TOML.
119. *Decision.*
     *Approved.*
     **A recipe's unknown source (section 11.1 rule 8).**
     `lock.unknown_source`, the condition of section 13.2, as the product has it.
     *Alternative:* a condition of its own in the `recipe` family.
120. *Decision.*
     *Approved.*
     **The parts of a selection, by source (section 11.4 rule 7).**
     A part that the source does not take, and a needed part that is absent, are `recipe.invalid_selection`.
     The table follows from section 9.12; this entry records that a `chembl` selection states no record sets of its own.
     *Alternative:* let a `chembl` recipe repeat its query names as record sets.
121. *Decision.*
     *Approved.*
     **The query text (section 11.5 rules 1 and 4).**
     `sql` holds text and `sql_file` holds a path; a query gives exactly one.
     Both, neither, an empty text, and a name that breaks its pattern are `recipe.invalid_selection`.
     The example of draft 5 put a path in `sql`.
     *Alternative:* one member whose value is read as a path when a file of that name exists, which would make `content` depend on the filesystem.
122. *Decision.*
     *Approved.*
     **What a reader checks of record-set references and names (sections 9.8, 9.12).**
     In a lock with no parent, a reference of kind `record_set` must be the data root of another record set of the same lock.
     A record set of `rcsb` or `pubchem` that this document does not list is rejected wherever a lock names it, in a derived lock too.
     Section 13.3 rule 5 already required the second; no implementation checked the first.
     *Alternative:* leave references unchecked, because a reader cannot check them once a lock has a parent.

### Added in Draft 7

Entries 123 to 127 answer a defect that a run under two interpreters showed, and the points that were queued after draft 6.

123. *Decision.*
     *Approved.*
     **A recipe is TOML 1.0.0 on every interpreter (section 11.1 rule 7).**
     The four additions of TOML 1.1.0 are rejected by rule, and not by whatever version a parser happens to read.
     Draft 6 said "TOML 1.0" and both implementations, and the vector generator, accepted TOML 1.1 under Python 3.15, whose library reads it.
     One recipe then gave a lock on one interpreter and an error on another.
     *Alternative:* allow TOML 1.1.0; every implementation on an older interpreter would then need a parser of its own, and a recipe that uses the new syntax would not be read by tools that know only TOML 1.0.
124. *Decision.*
     *Approved.*
     **One ID over two contents is an ID mismatch (section 10.3 rule 5).**
     Two locks, or two summaries of locks, with one `snapshot_id` and different record sets are rejected with `lock.snapshot_id_mismatch`, and likewise for `licensing_id`.
     At least one of the two IDs is then not the digest of what it comes with, which is what those conditions mean, and the exit code 4 is the one that a pipeline gates on.
     *Alternative:* an internal error with exit code 1, on the reading that checked locks cannot differ in this way, so that only a defect of the caller can cause it.
     That reading is correct about the cause and hides an integrity failure behind the code for a crash.
125. *Decision.*
     *Approved.*
     **An ID list holds at least one ID (sections 9.4, 11.2).**
     An empty list in a recipe, and an ID file with no ID, are rejected with `recipe.invalid_selection`; a reader rejects `"ids": []`.
     An empty list is most likely a failed export, and reading it as no list would select everything in a window.
     *Alternative:* a valid empty selection, which gives a lock with no records; both implementations accepted it before this draft.
126. *Decision.*
     *Approved.*
     **Conditions for a malformed rule and a malformed key (section 9.9 rules 5 and 6).**
     A malformed rule is `registry.invalid`.
     A record's key that does not hold exactly the key columns is `record.column_mismatch`, and a key value of the wrong type is `canonical.type_mismatch`: the conditions that a record has for the same faults.
     *Alternative:* no condition for a key, because a key comes from an adapter and a wrong one is a defect.
127. *Decision.*
     *Approved.*
     **The date that a timestamp states is itself in the calendar (section 12.1 rule 3).**
     A timestamp in the year 0000 is `date.invalid`, even when its UTC date is 0001-01-01.
     *Alternative:* judge a timestamp by its UTC date alone, or use `canonical.date_out_of_range`.

### Added in Draft 8

Entries 128 to 134 settle the points that a differential test of the product against the independent verifier raised, and two reviews of draft 7.

128. *Decision.*
     *Approved.*
     **`T` and `Z` in either letter case (section 12.1 rule 4).**
     RFC 3339 allows the lowercase letters and lets a specification forbid them.
     This document does not forbid them, so that no valid RFC 3339 timestamp is rejected.
     The independent verifier accepted lowercase and the product did not.
     *Alternative:* uppercase only, the stricter profile that RFC 3339 permits.
129. *Decision.*
     *Approved.*
     **An empty list of file kinds or of headings states nothing, on every source (section 11.4 rule 5).**
     A list may be empty exactly where leaving it out means the same thing: no file kinds, no headings.
     An empty ID list and an empty list of record sets are rejected (entries 88 and 125), because leaving those out means discovery or the default record sets.
     So an empty list of file kinds on a `pubchem` source is accepted, as the product has it.
     *Alternatives:* reject every empty list; or accept an empty list only on a source that takes the part.
130. *Decision.*
     *Approved.*
     **A license key that is not an object is `record.column_mismatch` (section 9.9 rule 6).**
     It holds none of the key columns, as a line of the record carrier that is not an object holds none of the members (entry 102).
     The independent verifier reported this condition, and the product reported `canonical.type_mismatch`.
     *Alternative:* `canonical.type_mismatch`.
131. *Decision.*
     *Approved.*
     **The numbers of a TOML text are limited by rule (section 11.1 rule 7).**
     An integer is 64-bit, as TOML 1.0.0 says, and a float that rounds to an infinity is rejected.
     Both are decided by the text.
     Before this draft both implementations accepted 2^63, read `1e400` as an infinity, and took their limit on a long integer from a setting of the interpreter.
     *Alternatives:* accept whatever the TOML library accepts; or read a float that overflows as `inf`.
132. *Decision.*
     *Approved.*
     **A nesting cap of 32 for the values of a TOML text (section 11.1 rule 7).**
     It is the cap of section 2.6, counted in the same way, on arrays and inline tables.
     Before this draft the depth that an implementation could read depended on the recursion limit of the interpreter and on the call stack.
     Dotted keys and table headers are not counted, because they nest no value.
     *Alternatives:* another cap; or a cap on the depth of the parsed document, which would count dotted keys too.
133. *Decision.*
     *Approved.*
     **A defect comes before a fixed exit code (section 1.6 rule 2).**
     What provsnap ships or builds itself is a fourth origin, with exit code 1 for every condition.
     The seventeen fixed codes are fixed among the other three origins.
     *Alternative:* a fixed condition keeps its code whatever the origin, as the product has it; a lock that provsnap wrote and cannot read would then exit with the code for a usage error.
134. *Decision.*
     *Approved.*
     **A registry in TOML is read by the same step (section 9.9 rule 10).**
     Step (a) of section 11.1 rule 7 applies to it, so that a registry loads alike under every interpreter.
     This fixes how the text is read.
     It does not fix the registry's format, which stays open (entry 109).
     *Alternative:* leave it to the specification of that format.

### Added in Draft 9

Entries 135 to 141 follow a review of the product and the independent verifier at draft 8, and a reading of the source of Python's TOML library for Python 3.12 to 3.15.
The reading covered every limit or behavior that depends on the interpreter, on a setting of it, or on the call stack.

135. *Decision.*
     *Approved.*
     **A key of a TOML text has at most 32 parts (section 11.1 rule 7).**
     Python's TOML library caps the parts of a key at the recursion limit that the interpreter has when the library is loaded, and it reports a longer key with an error of another kind.
     So a key of 600 parts was read under one setting and failed under another, in both implementations.
     The cap of 32 is decided by the text, before any library reads it, for a recipe and for a registry alike.
     *Alternative:* another cap.
136. *Decision.*
     *Approved.*
     **Each key is counted alone (section 11.1 rule 7).**
     The ruling behind entry 135 caps the parts of dotted keys and of table headers.
     This document reads it as a cap on each key by itself.
     A header of 32 parts with a key of 32 parts under it is within the limit, and so is a key of 32 parts in an inline table that is the value of another such key.
     There are three reasons.
     The library applies its own limit in this way, to one key at a time and never to a header joined with a key.
     So this reading removes exactly the dependence that was found, and every key that the library reads stays within what it guarantees.
     The key by itself decides, with no state from an earlier line.
     And the other reading, carried through to inline tables, would reject texts that the approved cap on nesting accepts, such as the vector `toml-nesting-32-inline-tables`, whose innermost value lies under 33 keys.
     The cost is that the limits do not bound the depth of the whole document (entry 137).
     *Alternatives:* count a header together with the key under it, so that no path from the top of the document to a pair has more than 32 parts.
     Another is to cap the depth of the parsed document, which entry 132 names and does not take.
137. *Decision.*
     *Approved.*
     **An implementation does not fail by a limit of its own (section 11.1 rule 7).**
     A text within the four limits is read alike everywhere, so an implementation that cannot read one has a defect, and it does not call the text invalid.
     Reading such a text takes a bounded depth of calls: with Python's TOML library, about 100 frames, and about 140 on the first use under Python 3.15.
     Within the limits a value can still lie under 1,088 keys, which is deeper than a recursive function can go on the default call stack of CPython.
     No recipe is that deep, so such a document is `recipe.invalid_structure`, and the rule requires that an implementation reports it and does not exhaust its stack, as section 2.6 requires for JSON.
     *Alternative:* cap the depth of the document in step (a), as in entry 136.
138. *Decision.*
     *Approved.*
     **Rule 2 of section 1.6 covers the 40 conditions only.**
     That a defect exits with code 1 is said of a condition of section 1.5 that provsnap's own declarations raise.
     An interrupt, a failure of the store, an upstream failure, drift, and a license block are not conditions, and each keeps its exit code.
     The product had given every one of them code 1 under the fourth origin.
     *Alternative:* none; this is a clarification of entry 133.
139. *Decision.*
     *Approved.*
     **A carriage return with a linefeed is one linefeed, in a multiline string too (section 11.1 rule 7).**
     TOML 1.0.0 lets a parser normalize the line endings of a multiline string, so the value of such a string depended on the library.
     Python's TOML library reads the pair as a linefeed everywhere, and the rule fixes that.
     *Alternative:* keep the pair as the file has it.
140. *Decision.*
     *Approved.*
     **The year 0000 and the seconds `60` are rejected in a TOML text (section 11.1 rule 7).**
     RFC 3339 can write both, so TOML 1.0.0 allows both, and a TOML library may accept them.
     Python's rejects both: its dates start at the year 1, and its seconds end at 59.
     The rule follows the calendar of section 2.4, which starts at 0001-01-01, and the library that the product uses.
     No recipe needs either.
     *Alternative:* accept both in step (a) and leave them to the recipe model, which needs a TOML library that can read them.
141. *Decision.*
     *Approved.*
     **The value of a TOML float, and a NaN without a sign (section 11.1 rule 7).**
     A float is the binary64 value nearest to its text, with a tie going to the even significand, as in section 3.3, so that its value does not depend on the float parser of a platform.
     `nan`, `+nan`, and `-nan` are one value, because TOML 1.0.0 leaves the sign and the payload of a NaN to the implementation.
     *Alternative:* leave both to the implementation, as TOML 1.0.0 does.

### Added in Draft 10

Entries 142 to 189 bring the `pubchem` selection in line with the design decisions on PubChem that followed draft 9, and give every source one source filter.
Annotations are selected by heading and no longer per compound, named compounds stay as a second option, and PubChem's bioactivity data are selected by assay.
Entries 142 to 150 record what those decisions settle, and entries 151 to 169 are what this draft adds to them.
Entries 172 to 176 follow an independent review of the draft.
Later rulings settle entries 170, 172, and 173, and entry 174 records what earlier decisions already settle.
Entries 175 and 176 are decisions that the review showed to be missing.
Entries 177 to 179 close gaps that the first implementations of the draft found.
Entries 180 to 188 give every source one source filter: a later ruling settles entries 180 to 183 and 187, and with them entry 177, and entries 184 to 186 and 188 are what this draft adds.
Entry 189 says which list of headings a rebuild from a lock reads.

142. *Settled.*
     **A `pubchem` selection has up to three parts, recorded separately (sections 9.12, 11.4).**
     Whole headings are the main use, named compounds are a second option beside them, and assays select bioactivity data.
     One source may combine them, and a record set then holds the union of their records.
     The design decisions name whole headings and named compounds as two parts of one source, and bring bioactivities into this draft.
     That the assays are a third part of the same source, and that a selection needs at least one part, is this draft's (entry 153).
     Draft 9 selected annotations per compound, with one flat list of headings.
143. *Settled.*
     **A whole-heading selection lists no compound IDs (sections 9.4, 9.12).**
     `select.ids` holds the named compounds only, and it is null when the recipe names none.
     Draft 9 required an ID list of every `pubchem` selection, and that rule is gone.
144. *Settled.*
     **A heading entry records its heading, its heading type, and its own restrictions (section 9.12).**
     The heading is the leaf `TOCHeading` exactly as PubChem spells it, and the only heading type of lock version 1 is `Compound`.
     A restriction to named sources or to license labels is set on each entry, and not once for the selection.
     The restriction to sources is the source filter of entry 180, which can also exclude.
     The heading types are a closed vocabulary that grows as entry 65 says.
145. *Settled.*
     **A plain heading also selects its complete variant (section 9.12).**
     Where PubChem has a heading named as the plain heading with `(Complete)` after it, its annotations are read too and kept as records of their own.
     How a writer knows that a variant exists is entry 170, and that the entry's restrictions bind the variant is entry 175.
146. *Settled.*
     **A whole-heading selection also takes the compounds that its annotations link (section 9.12).**
     This is on by default, a recipe can turn it off, and `linked_compounds` records the choice.
     What this draft adds is entry 159.
147. *Settled.*
     **Links are record sets of their own, and so are summary rows (section 9.12).**
     An annotation record lists no compounds.
     The compound links of annotations, the compound links of bioactivity rows, and the target links of assays are three record sets.
     The deposited rows of pinned assays and the summary rows of the bulk file are two more, and never one.
148. *Settled.*
     **Deposited rows may claim `exact`, and summary rows are `dated` at best (sections 9.7, 9.12).**
     The claim of `exact` is conditional: a repeat read must have shown that a past version of an assay comes back byte for byte.
     Section 9.7 therefore admits for `exact`, beside archived inputs, the versioned records that a selection pins.
     The bulk bioactivity file is an observed artifact.
     What this draft adds is entries 167 and 176.
149. *Settled.*
     **A label restriction records its registry in `content` (section 9.12).**
     The registry is written with its version and its digest, in the form of `licensing.registry`.
     It is null when no entry has labels, so it enters the snapshot ID only when a selection uses labels.
     Where it lives, and what a reader does with it, is entry 161.
150. *Settled.*
     **The bioactivity part names assays, and the lock pins each one (sections 9.12, 11.2).**
     A recipe gives an explicit list of AIDs with a filter on their depositors, and the rows that ChEMBL deposited are included by default.
     The lock records each assay that it reads with the version and the revision that it resolved to.
     Selection by target is not in this draft (entry 171).
151. *Decision.*
     *Approved.*
     **The seven record sets of `pubchem`, and their names (sections 9.12, 11.4).**
     `annotations` and `compounds` keep their names.
     The five new ones are `annotation_compound_links`, `bioactivities`, `bioactivity_compound_links`, `bioactivity_target_links`, and `bioactivity_summaries`.
     A link record set is named after both ends of its links, because a later heading type will link other things than compounds.
     The `_id` prefixes follow from section 4.2 rule 4.
     *Alternative:* shorter names, such as `annotation_links` and `targets`.
152. *Decision.*
     *Approved.*
     **The default record sets of each part (section 11.4 rule 3).**
     Whole headings give `annotations`, `annotation_compound_links`, and `compounds`.
     Named compounds give `compounds`, and the two annotation record sets when headings are asked of them.
     Assays give `bioactivities` and its two link record sets.
     The link record sets are in the defaults because an annotation record lists no compounds: without its links it cannot be joined to a structure.
     `bioactivity_summaries` is in no default, because it needs the bulk file, a download of about 3 GB.
     This changes the `pubchem` defaults of entry 77, which no released lock has used.
     *Alternative:* no link record set in a default.
153. *Decision.*
     *Approved.*
     **The shape of `select.options` for `pubchem` (section 9.12).**
     It has four members, which are always present: one for each part, and one for the registry.
     A part that the selection lacks is null, so a part is there or it is not, and nothing inside an absent part needs an empty value.
     A list of labels that an entry does not state is null and never an empty array, and a source filter is always an object (entry 180).
     Every list is sorted in byte order and holds no element twice, and a list of heading entries is sorted by heading and then by heading type.
     That the assays are a third part of the one `pubchem` source, and not a source of their own, follows from entry 34: a recipe names a source once.
     A selection needs at least one of the three parts.
     *Alternatives:* one flat object with an empty array for each list that is not used, as draft 9 wrote `"headings": []`.
     Another is to name the heading list of the named-compound part `entries`, as the other two parts name their lists, because `headings` is also the name of the whole-heading part.
154. *Decision.*
     *Approved.*
     **One heading twice (section 11.4 rule 3).**
     In one list, entries that are equal after normalization are one entry, as a repeated heading was in draft 9.
     Two entries of one list for the same heading and heading type that differ in a restriction are rejected, because the list would not say which restriction holds.
     One heading may stand in both lists: the parts are recorded apart and their records are combined into one union, so each entry keeps its own meaning.
     *Alternatives:* merge two such entries of one list into their union; or reject a heading that stands in both lists.
155. *Decision.*
     *Approved.*
     **`sources` and `labels` on one entry intersect (section 9.12).**
     An annotation is selected when both hold, because each restriction narrows.
     The elements of one list are alternatives.
     *Alternative:* a union, in which either restriction is enough.
156. *Decision.*
     *Approved.*
     **An empty restriction is rejected (section 11.4 rule 5).**
     An empty list of labels, or an empty list of a source filter, is not read as no restriction.
     An empty list to include selects nothing at its word, and everything when it is read as no restriction, so it is rejected and not read either way.
     For a source filter the rule is settled (entry 180), and for labels it awaits approval.
     This is the rule of entry 129: a list may be empty only where leaving it out means the same thing.
     An empty list of heading entries still states nothing, as entry 129 has it, while an empty list of AIDs is rejected like an empty ID list (entry 125).
     The difference is where the lists come from: IDs often come from a file, where an empty list is an accident, and heading entries are written in the recipe.
     *Alternatives:* read an empty restriction as none; or reject an empty list of whole-heading entries too.
157. *Decision.*
     *Approved.*
     **A recipe may name a complete variant directly (section 9.12).**
     Such an entry selects that heading alone, without the plain heading, and it has no variant of its own.
     The rule knows a variant by the end of its name, a space and `(Complete)`, which is how all 89 variants in PubChem's list of headings are spelled, each beside its plain heading.
     *Alternative:* reject a heading that ends so, and reach the variants only through their plain headings.
158. *Decision.*
     *Approved.*
     **What is asked of named compounds (section 9.12).**
     The named-compound part has a list of the same heading entries as the whole-heading part, restrictions included, or the flag `all_headings`, or neither.
     The flag and a list exclude each other.
     `all_headings` means every heading of heading type `Compound`, complete variants included, with no restriction.
     The variants are read from the pages of the variant headings (entry 172), so `all_headings` costs about 290 pages more, for PubChem's 89 variants, however few compounds are named.
     For an annotation that only this part selects, the link record set holds the links to the named compounds alone.
     A compound's own record gives no other link, and a record set must not depend on the fetch path.
     *Alternatives:* plain heading names without restrictions for named compounds; or every link of every selected annotation, which would force the per-heading path.
159. *Decision.*
     *Approved.*
     **`linked_compounds` and the record sets (sections 9.12, 11.4 rule 3).**
     The toggle belongs to the whole-heading part, so a recipe that states it without a whole heading is rejected.
     When the recipe does not state it, it is true exactly when the record sets include `compounds`.
     So a recipe that asks for `annotations` alone gets no compounds, and does not have to say so twice.
     Stated as true beside record sets that leave out `compounds`, it is rejected.
     More generally, every selected record set needs a part that feeds it, and every part must feed a selected record set, as draft 9 rejected `annotations` without headings and the reverse.
     *Alternative:* a fixed default of true, with a rejection whenever the stated record sets leave out `compounds`.
160. *Decision.*
     *Approved.*
     **Labels are license IDs that the registry assigns to annotations (sections 9.12, 11.4 rule 3).**
     The decision record on the license engine defines a label as a license ID that the registry's rules assign.
     A label that no rule of the resolving registry assigns to an annotation is rejected when the recipe is normalized.
     So a misspelled label, or one that the registry uses only for other record sets, cannot select nothing in silence.
     A reserved ID is not a label: it marks a record that no reviewed rule covers, and a label restriction asks for reviewed terms.
     That is checked first and by itself, so a reserved label breaks that rule alone, and the registry is asked about the other labels only.
     Labels are compared as bytes, as license IDs are.
     *Alternatives:* accept any license ID and let an unknown one match nothing; or allow the reserved IDs.
161. *Decision.*
     *Approved.*
     **Where the registry of a label restriction lives, and what a reader checks (section 9.12).**
     It is the member `registry` of the `pubchem` options, once for the selection, because one run resolves every label against one registry.
     A reader checks its form, and that it is there exactly when an entry has labels.
     A reader does not require it to equal `licensing.registry`, because the same `content` can be assessed again under a newer registry (section 9.8).
     In a lock that one run writes from a recipe the two are equal, and nothing checks that.
     A reader cannot require it even of a lock with no parent: a lock that is assessed again keeps the empty `parents` of its `content`.
     *Alternative:* a registry in each entry that has labels.
162. *Decision.*
     *Approved.*
     **Assay IDs, versions, and revisions (sections 9.12, 11.2).**
     An AID has the grammar and the canonical form of a compound ID.
     It is a string, sorted in byte order, like every ID of a lock.
     `version` and `revision` are integers of at least 1: every assay that the research probes read had both at 1 or above.
     They are the assay's own two numbers, and not the version of a result row.
     PubChem's format lets a description lack a revision.
     An assay that is read and that is served without a revision, or with a version or a revision of 0, cannot be pinned, and the run ends as an upstream failure (entry 179).
     That a recipe names assays only is settled: the lock records the version that each AID resolved to (entry 150).
     *Alternative:* allow a revision of 0.
163. *Decision.*
     *Approved.*
     **Each part accounts for its own IDs (sections 9.4 rule 7, 9.12).**
     `select.missing` keeps its meaning and its rules: it holds named compounds, in the form of `ids`.
     The assays that are not read are in `assays.missing`, and the linked compounds that are not selected are in `headings.missing`.
     One list for all three would need a kind on every element, on every source, because compound 1000 and assay 1000 collide.
     A linked compound is also not in `ids`, so rule 1 of section 9.4 could no longer be checked.
     A compound that `select.missing` and `headings.missing` both hold has the same reason in both, and a compound that is selected as named is not missing as linked; a reader checks both.
     The list of assays is never compared with a list of compounds.
     *Alternative:* one `missing` list whose elements carry a `kind`.
164. *Decision.*
     *Approved.*
     **A linked compound that upstream does not return is `not_found` (section 9.12).**
     The reasons say what upstream answered (section 9.4 rule 4), and a link is not an answer about the compound's own record.
     `removed` is used when upstream says that it withdrew the compound.
     The decision record on the selection leaves this reason open.
     *Alternative:* a reason of its own, such as `unresolved_link`.
165. *Decision.*
     *Approved.*
     **An assay that the source filter drops (sections 9.4, 9.12).**
     The form of the filter is settled (entry 180): one list, to include or to exclude, of DSNs.
     What this draft adds is the outcome for a requested assay that the filter drops.
     Such an assay is not an error.
     It is listed in `assays.missing` with the new reason `excluded_source`, as an ID that a window excludes is listed with `outside_window` (entry 38).
     So a recipe can take a list of assays from elsewhere and drop those of one depositor, and the lock still accounts for every AID.
     The filter drops whole assays, because an assay has one depositor, and it will matter more once assays are selected by target.
     The DSN stands in each assay's description, so a selection with a filter costs one description request for each requested assay, on the bulk path too.
     *Alternatives:* reject a recipe that names an assay which its own filter excludes; or drop such an assay without a trace.
166. *Decision.*
     *Approved.*
     **Summary rows take the same filter, and every assay has a version (section 9.12).**
     `bioactivity_summaries` holds the summary rows of the assays in `assays.entries`; that both paths take the one list of AIDs is entry 173.
     One source filter decides both paths.
     Every assay in `entries` has a version and a revision, also when only the summary rows are requested, although the bulk file states neither.
     They say what PubChem's interface served when the lock was made.
     The summary rows are not tied to them: the bulk file has a date of its own.
     *Alternative:* null versions when no per-assay record set is requested.
167. *Decision.*
     *Approved.*
     **What a reader checks of the bioactivity record sets (section 9.12).**
     In a lock with no parent, all four have observed inputs.
     `bioactivities` is `exact` or `forward`, `bioactivity_summaries` is `dated` or `forward`, and the two link record sets are `forward`.
     The target links are `forward` although an assay's targets stand in its description at the pinned revision: the design decision that allows `exact` names the deposited rows only.
     The responses of the per-assay path are classed as observed, although a pinned version is served again.
     A large assay is read in pages through a list key whose lifetime upstream does not state, and listing every response as a pinned artifact would tie the snapshot ID to PubChem's serializer.
     So `pubchem.bioactivities` is the first record set that can be `exact` with observed inputs, and what makes it rebuildable is the version pin in the selection.
     *Alternatives:* class the responses of pinned versions as pinned artifacts, and list them in `content.artifacts`; or allow `exact` for the target links too.
168. *Decision.*
     *Approved.*
     **A window tests the named compounds only, and never stands beside linked compounds (sections 9.5, 9.12).**
     The named compounds are the only dated units that a `pubchem` selection names, and annotations and deposited rows carry no public date.
     A window without named compounds is rejected.
     So is a window on a selection whose whole-heading part takes linked compounds: a compound that the window excludes as named, and that an annotation links, would be listed as missing and selected at once.
     Both rejections can be lifted later without changing what any lock means.
     So a window that tests linked compounds, as a split by date over whole headings would need, stays a pure addition.
     *Alternatives:* test the linked compounds too, which needs a decision on what such a window means; or accept a window beside linked compounds and let each part account for itself.
169. *Decision.*
     *Approved.*
     **The compounds of bioactivity rows are not fetched (section 9.12).**
     `linked_compounds` covers the links of annotations.
     The bioactivity part feeds `compounds` nothing: one screen can link several hundred thousand compounds, and no design decision asks for them.
     A recipe that wants their structures names the compounds.
     *Alternative:* a second toggle, for the bioactivity part.
170. *Settled.*
     **A heading that PubChem does not have is rejected (sections 9.12, 11.4 rule 3).**
     A writer reads PubChem's list of headings once in a run.
     It rejects an entry whose heading the list lacks for its heading type, with `recipe.invalid_selection`, and it reads a complete variant exactly when the list holds it.
     So a misspelled heading stops the run, as an empty ID file does, and a lock needs no member for it.
     The rejection belongs to the making of a lock from a recipe: a rebuild from a lock reports a heading that has vanished as drift.
     This entry was open when draft 10 was first written.
171. *Settled.*
     **Items remaining after draft 10 (sections 4.2, 9.12).**
     (a) The `_id` templates and schemas of the PubChem record sets are fixed in ADR 0095 and ADR 0096.
     (b) UTF-8 text repair is recorded in the PubChem annotation schema (ADR 0096).
     (c) PubChem's `fetch` option follows entry 40.
     (d) Selection of assays by target and bulk selection by key wait for 0.2 (ADR 0101).
172. *Settled.*
     **The complete variants of named compounds are read from the variant headings' pages (section 9.12).**
     A compound's own record holds no complete variant, so of the two paths that may serve named compounds, one would select fewer records than the other.
     The variant annotations of named compounds are therefore always read from the pages of the variant heading and filtered to those compounds, whatever path serves the plain headings.
     The selection is then the same on every path.
173. *Settled.*
     **Both bioactivity paths select by the explicit list of AIDs (section 9.12).**
     The summary rows of the bulk file are selected by the same list as the deposited rows.
     A lock is at most 64 MiB, so one selection holds about 490,000 assays in the suggested file form, which is fewer than the largest depositor has.
     A bulk selection by a key, such as a depositor, is reconsidered together with selection by target, before provsnap 0.1 (entry 171).
174. *Settled.*
     **A named compound is resolved against the compound records, whatever is selected (section 9.12).**
     Every requested ID is selected or listed as missing, and the IDs of named compounds are a requested ID list like any other.
     The decision records on the selection and on PubChem's fetch paths say so: a compound ID that PubChem does not return, named or linked, is listed as missing.
     So a writer looks up every named compound, also when `compounds` is not a selected record set and the annotations come from heading pages, and it reads the compound's public date when the selection has a window.
     Otherwise, a compound that PubChem does not have would link no annotation and leave no trace, and `select.missing` would depend on the fetch path.
     The revision of this draft first listed this as a decision, with an alternative that would have broken that accounting.
175. *Decision.*
     *Approved.*
     **The restrictions of an entry bind its complete variant (section 9.12).**
     A plain entry selects the annotations of its variant under the entry's own restrictions to sources and to labels.
     The design decisions say that the variant is read, and not under which restrictions.
     An entry that is restricted to a label would otherwise bring in complete items under another license.
     *Alternative:* read the variant whole, whatever the entry restricts.
176. *Decision.*
     *Approved.*
     **A writer does not choose a tier (sections 9.7, 9.12).**
     Where a reader allows two tiers for one record set, as `exact` or `forward` for `pubchem.bioactivities`, the adapter's decision record states which one each version of its transform writes.
     The tier is in `content`, so two writers that chose differently would give two snapshot IDs for one recipe and one upstream state.
     A transform that claims another tier is a new version of the transform, and when the evidence for `exact` fails, the next version claims `forward`.
     *Alternative:* state in this document the condition that decides each tier.
177. *Settled.*
     **A record with no value is in no list (section 9.12).**
     An assay whose description names no depositor has no value, and neither has an annotation whose source the source table lacks, or a `chembl` row with a null in its source column.
     Such a record passes a filter that excludes, and it does not pass a filter that includes.
     An assay that does not pass for that reason is listed in `assays.missing` with `excluded_source`, like any other assay that does not pass.
     This entry was a decision about assays alone before the ruling on the source filter.
178. *Decision.*
     *Approved.*
     **Copies of one annotation (sections 6.1, 9.12).**
     The identity of an annotation is settled: its `ANID`, its heading, and its heading type.
     So is the path on which an annotation that links two named compounds arrives once for each of them.
     This draft adds when two copies are one annotation: they agree in every hashed value and in their license keys.
     They are then one record, with the links of all its copies.
     The keys are compared, and not the license that a registry derives from them, so whether two copies agree does not depend on the registry.
     The copies agree in every hashed value when their records have one record hash (section 4.3), so two spellings of one number are one value.
     The copies agree in their keys when they hold the same keys, in any order, and a key is compared as it stands, with no trimming.
     Copies that disagree are two records with one `_id`, which section 6.1 already rejects with `record.duplicate_id`, here as a fault of upstream.
     The copies are compared before any restriction applies, among the copies that the parts read, so a restriction cannot hide a conflict by matching one copy only.
     The pager of a heading's pages rejects any `ANID` that is repeated in those pages, also when the copies are equal; that is a check of the paging, and it stays.
     The test of what is compared is made for each copy.
     A copy that links no selected named compound stands in a record that the named-compound part does not read, so it is not compared, also when it disagrees with a copy that is read.
     The path of named compounds fixes which records a writer reads.
     That the rule counts a copy by its own links, and not by the links of its annotation, is this draft's reading of it.
     A disagreement is found only where upstream serves the copies.
     An annotation that links two named compounds arrives twice on the per-compound path, and once in a heading's pages.
     So a run may end on the one path and write a lock on the other, and which path a run takes is the planner's choice.
     That is accepted knowingly: section 14 bars `content` from depending on the path, and a run that ends writes none.
     When the copies agree, both paths write the same record.
     *Alternatives:* require the copies to be equal byte for byte, which the two endpoints cannot give, because each returns fields that the other lacks; or merge copies that disagree, taking one of them.
     A third alternative makes the test once for the annotation: every copy that upstream holds is compared when one copy is read, so a writer would read the records of compounds that the selection does not select.
     A fourth compares the licenses in place of the keys, and so merges copies whose keys differ under two rules of one license.
179. *Decision.*
     *Approved.*
     **The source filter comes before the pin (section 9.12).**
     A version and a revision are needed of an assay that is read, and of no other.
     An assay that the filter drops is listed with `excluded_source` whatever upstream serves as its version and its revision, also when it serves none.
     An assay that passes the filter and has no revision, or a version or a revision that is not an integer of at least 1, cannot be pinned, and the run ends as an upstream failure.
     *Alternative:* end the run for any served assay without a usable version, dropped or not, which is how the independent verifier first read the rule.
180. *Settled.*
     **One source filter for every source (sections 9.12, 11.4 rule 8).**
     A filter gives one list, to include or to exclude, and the lock records it as an object with both members, of which at most one is not null.
     Its values are strings, and an empty list, or both lists, is rejected.
     A value that upstream does not have is rejected when a lock is made from a recipe, and is drift on a rebuild.
     Section 9.7 classes a difference from upstream by the tier of the record set, and for the tier `exact` it is an integrity failure.
     No filter meets that case today: a `chembl` release is pinned, and the DSN of an assay comes from its pinned description.
     The member is named `sources` wherever it stands.
     So the `depositors` and the reason `excluded_depositor` of the first form of this draft became `sources` and `excluded_source`.
     License labels stay a list that includes only.
181. *Settled.*
     **A `pubchem` source filter holds DSNs (section 9.12).**
     PubChem gives a source a display name, which has changed over the years, and a DSN, which it does not change.
     Annotations carry the display name and assay descriptions the DSN, so the two filters of the first form of this draft tested two different names.
     The lock records DSNs only, and a recipe may write a DSN or a current display name.
     A writer maps one to the other through PubChem's source table, which it reads once in a run.
     An annotation whose name the table lacks has no value.
     The rules of the license registry match a `pubchem` source by its DSN as well.
182. *Settled.*
     **A `chembl` query filters on a declared column (sections 9.12, 11.5).**
     The key is `src_id`.
     A query that states a filter names the declared column that gives it, as `source_column`.
     The filter tests each row after the statement runs, as the window tests the column of the publication year.
     So the rules on the SQL text do not change, and a verifier checks every record against the filter from the lock alone.
183. *Settled.*
     **`rcsb` has no source filter (sections 9.12, 11.4).**
     No field of an entry is provenance in the sense that these filters serve: the fields that name a site say where an entry was deposited or processed.
     A recipe that states a source filter on an `rcsb` selection is rejected.
     Under section 13.3 rule 1 this holds for all of lock version 1.
184. *Decision.*
     *Approved.*
     **How a name becomes a DSN (section 9.12).**
     A name that the source table holds as a DSN, or as a display name, resolves to the DSN of that source, and two names of one source are one value.
     A name that the table gives to two sources is rejected: as the DSN of one and the display name of another, or as the display name of both.
     No such name is in the table today.
     An annotation whose display name the table gives to two sources has no value, like one whose name the table lacks.
     A display name is not recorded.
     So two recipes that name one source in two ways give one `content`, and a rename upstream does not change a snapshot ID.
     *Alternatives:* prefer the DSN when a name is both, and let the first match win otherwise; or end the run as an upstream failure when an annotation's name is that of two sources.
185. *Decision.*
     *Approved.*
     **The values and the column of a `chembl` filter (sections 9.12, 11.4 rule 8, 11.5).**
     That a value is a string is settled (entry 180).
     This draft adds its form: a `src_id` in decimal digits with no leading zero, at most 2^53 - 1, sorted in byte order like every ID of a lock.
     Zero is a valid `src_id`.
     `source_column` is a declared column of type `int` with `hashed: true`, so that the data root covers the value that the filter tested.
     It may be nullable, and a null there is no value.
     `source_column` is stated exactly when a filter is stated.
     Every fault of a filter is `recipe.invalid_selection`, a malformed value included.
     *Alternatives:* a source column that need not be hashed; or `recipe.invalid_id` for a value that is not a `src_id`.
186. *Decision.*
     *Approved.*
     **The filter comes before the window, and the condition of a record that fails it (section 9.12).**
     The candidates of a window are the units that the selection would hold without it (section 9.5 rule 3).
     So a row that the source filter drops is no candidate, and the window counts it neither as undated nor as imprecise.
     This draft says so for a `chembl` query.
     That a verifier checks every record against the filter is settled (entry 182).
     This draft adds the condition of a record that fails: `record.invalid_value`, as for a record whose `_id` disagrees with its key columns.
     *Alternatives:* count the rows that the filter drops among the excluded rows of the window; or a condition of its own for a record that fails the filter.
187. *Settled.*
     **The license key of an annotation whose source has no DSN (section 9.12).**
     The rules of the registry match by DSN, and an annotation whose name the source table lacks has no value.
     A key holds a string or null for each key column (section 9.9 rule 6), so the key of such an annotation holds null where the DSN would stand.
     So only a rule that expects null there matches it (section 9.9 rule 7), and without such a rule the annotation is unverified (section 9.9 rule 8).
     The run does not end: the ruling took "no value" over an upstream failure.
     This entry was a decision of this draft until its review showed that the ruling settles it.
188. *Decision.*
     *Approved.*
     **An empty display name names no source (section 9.12).**
     A DSN is not empty, and nothing said whether a display name may be.
     The empty string is no display name: a row of PubChem's source table whose display name is empty is found by its DSN alone.
     So the empty string in a recipe is rejected, and an annotation whose `SourceName` is empty has no value, like an assay whose description gives an empty DSN.
     The annotations of such a source cannot be included by its DSN, because nothing ties them to it.
     *Alternative:* let an empty display name name its source like any other name, which is how the two implementations first read the draft.
189. *Decision.*
     *Approved.*
     **A rebuild reads the heading list of its own run (section 9.12).**
     A writer reads PubChem's list of headings once per run, and a lock records no list.
     Nothing said which list a rebuild from a lock reads.
     It reads the list of its own run, and that list decides which complete variants an entry reads and what `all_headings` stands for.
     So a heading that PubChem has added or dropped since the lock was made can change what a rebuild selects, and that is drift, as for the heading of an entry that has vanished (entry 170).
     The rejection of an unknown heading stays with the making of a lock from a recipe.
     *Alternative:* record in the lock the headings that `all_headings` and the variants stood for when it was made, and read exactly those on a rebuild, which changes the `pubchem` options.

### Added in Draft 11

Entries 190 to 196 follow an audit of the product and the independent verifier against the security controls of the design, and the rulings on it.
Entries 190, 191, 193, and 194 record what the first rulings settle: two rules on filenames, a size cap on a recipe file, and a larger corpus of malformed locks in the vectors.
Entries 192 and 195 were the decisions of the first form of this draft.
A later ruling settles entry 192 in another way, with a condition of its own for a filename that is not safe, and approves entry 195.
Entry 196 is what this draft adds to that ruling.

190. *Settled.*
     **A filename is neither `.` nor `..` (sections 9.6, 9.11).**
     The form of a filename allowed both, as the name of an artifact and as the name of the retrieval manifest.
     Each names a directory, so a path that is built from one leaves the directory that was meant.
     A full stop at the start of a name stays allowed, and so does every other name of full stops, such as `...`.
191. *Settled.*
     **Two artifacts of one source do not differ only in letter case (section 9.6).**
     `A.gz` and `a.gz` are two names in a lock, and one file on a filesystem that ignores letter case, which one of the supported platforms has by default.
     A lock that holds two such names for one source is rejected.
     The names are compared after ASCII lowercasing, as two license IDs of a registry are (entry 104), and a filename is ASCII, so no Unicode case mapping is needed.
     No name is folded, and artifacts of two sources may differ only in letter case.
192. *Settled.*
     **A lock that breaks a filename rule has the condition `lock.unsafe_name` (sections 1.5, 1.6, 9.6, 13.1).**
     The ruling behind entries 190 and 191 named no condition.
     The first form of this draft used `lock.invalid_structure`, which draft 10 gave a name with a `/` and two artifacts of one source with one name.
     A later ruling gives every fault of a filename one condition of its own, for every way in which a name could break a path.
     It covers a character outside the form of a filename, `.` and `..`, and two artifact names of one source that are equal or differ only in letter case.
     It holds for the name of an artifact and for the name of the retrieval manifest.
     A reader checks it in step 6 of section 13.1, after both ID checks, and its exit code is fixed at 2 for the first three origins, as for `lock.invalid_structure`.
     So the condition of a name with a `/`, and of two equal names of one source, is no longer `lock.invalid_structure`.
     No vector of draft 10 held either, so no vector of draft 10 changed its condition.
     This entry was a decision of the first form of this draft, with `lock.invalid_structure` as the condition.
193. *Settled.*
     **A recipe file is at most 64 MiB, with the condition `recipe.too_large` (sections 1.5, 1.6, 11.1 rule 7).**
     A recipe had no size cap, so a file of any size was decoded and parsed.
     The cap is that of a lockfile (entry 62), because the ID lists of a recipe end up in its lock.
     The size is tested on the bytes, before they are decoded, so a file over the cap has this condition whatever else is wrong with it.
     The condition is new, and its exit code is 2, fixed like the exit codes of the other `recipe` conditions.
     With it and with `lock.unsafe_name` (entry 192) this document names 42 conditions, of which nineteen have a fixed exit code.
     Entries 1, 133, and 138 give the counts of the drafts that wrote them, 40 and seventeen.
     The cap is on the recipe file alone: it sets none for a license registry or for a file that a recipe names.
194. *Settled.*
     **The vectors hold a larger corpus of malformed locks (section 13.1).**
     The reading vectors gain `Infinity` and `-Infinity`, `1e400`, and UTF-16 in both byte orders with and without a byte-order mark.
     They also gain a key that is repeated deep inside `content`, `licensing`, and `context`, an integer just below the range, an integer of 5,000 digits, and text that nests 1,000 and 100,000 levels deep.
     A third party's reader can be tested on them, as the two implementations of the project are.
     Each of these forms was rejected before this draft, with the condition that its vector gives: the steps of section 13.1 and their order fix it (entry 64).
     So section 13.1 gains no restriction.
     It says in more words what its restrictions meant.
     A repeated key is rejected at any depth, and a number token is tested as text, not by a value that a parser makes of it.
     A reader reports the condition and does not fail in another way.
     How a file in UTF-16 is read is entry 195.
195. *Decision.*
     *Approved.*
     **A lockfile is read as UTF-8 and as nothing else (section 13.1).**
     Step 2 tests that the bytes are well-formed UTF-8, and step 3 reads the text.
     Nothing said that the text is those bytes decoded as UTF-8, and a JSON parser may detect UTF-16 or UTF-32 by itself and read such a file.
     This draft says it: a reader does not detect another encoding.
     So the condition of a file in UTF-16 follows from its bytes.
     With a byte-order mark they are not well-formed UTF-8, and the file is `lock.invalid_encoding`.
     Without one, the bytes of ASCII text in UTF-16 are well-formed UTF-8 that holds `U+0000` beside every character, and the file is `lock.invalid_json`.
     The product and the independent verifier already report these conditions.
     *Alternative:* detect UTF-16 and UTF-32 from the first bytes of a file, as RFC 4627 described, and report every such file with `lock.invalid_encoding`.
     A lock in UTF-16 without a byte-order mark would then have the condition that names its fault, at the cost of a rule that guesses an encoding.
196. *Decision.*
     *Approved.*
     **Where the filename rules end, and when a reader checks them (sections 9.6, 13.1).**
     The ruling behind entry 192 names the faults of a filename and the step of the reader, and leaves three points to this draft.
     First, every string that is not a filename is a fault of a filename.
     The ruling lists a character outside the form, `.`, and `..`; the empty string and a string of more than 255 characters break the same definition, so they have the same condition.
     Second, a name that is not a string is a value of the wrong type, and stays `lock.invalid_structure`.
     Third, a reader checks the filename rules last in step 6, after every other rule of section 9.
     So a lock that breaks a filename rule and another rule of the structure is `lock.invalid_structure`, and section 13.1 still fixes one condition for every lock.
     The order of `artifacts` belongs to the structure, and two artifacts of one source with one name belong to the filename rules: for that pair the order asks only that no element sorts before the one in front of it.
     *Alternatives:* check the names first, wherever an artifact has a string as its name, so that a name that is not safe is reported as such whatever else is wrong with the lock.
     The other is to leave the length of a name to `lock.invalid_structure`, because a name that is empty or too long leads into no other directory.

## Appendix A. Known-Answer Vectors

`lock-v1-vectors.json` holds 920 vectors: 396 accepted and 524 rejected.
23 are marked `hand_check`: each is small enough to check by hand with the commands of Appendix B.

### A.1 Format

The file is one JSON object.
Its `conventions` member describes every input form in detail.
Its `count`, `rejected_count`, and `hand_check_count` members give the number of vectors, of rejected vectors, and of vectors marked `hand_check`.
Each element of `vectors` has:

| Member | Meaning |
| --- | --- |
| `id` | A unique name. This document cites vectors by it. |
| `section` | The section of this document that the vector tests. |
| `description` | What the vector shows. |
| `hand_check` | Present and true on a vector that is small enough to check by hand with the commands of Appendix B. |
| `input` | The input, in a form any language can read. |
| `canonical_bytes` | The exact bytes that are hashed, as UTF-8 text; null when they are not valid UTF-8, and null for a rejected vector. |
| `canonical_bytes_hex` | The same bytes in hexadecimal. Present when any byte is outside printable ASCII. |
| `sha256` | `digest(canonical bytes)`; null for a rejected vector. |
| `rejected`, `error`, `detail` | On a rejected vector: true, the code from section 1.5, and an informative note. |
| `same_as`, `differs_from` | The `id` of a vector whose digest this one equals, or differs from. |

For every accepted vector, `sha256` is the digest string of `canonical_bytes`.
For a Merkle vector the canonical bytes are the input of the final hash: nothing for an empty tree, `0x00 || leaf` for one leaf, and `0x01 || left || right` otherwise.
Such a vector also lists every leaf, every leaf hash, and every subtree hash.

Some rules produce a decision and not a digest.
Those decisions are a type name (section 3.1), the check of an index (6.1), a license (9.9), a verdict (9.10), an `_id` (9.12), a parsed TOML document (11.1), a normalized ID list (11.2), a UTC date (12.1), a window outcome (12.3), a `closed` value (12.4), and what a pass shows (12.5).
Three more are the accounting of a selection (9.4), the records that a `pubchem` selection selects (9.12), and the parts and the normalized form of a selection (11.4).
Two more are the rows that a `chembl` query selects (9.12) and the normalized source filter of a query (11.5).
A vector of what a `pubchem` selection selects gives PubChem's list of headings and rows of its source table as inputs, so nothing about upstream has to be inferred from the annotations.
A vector that normalizes a source filter gives what upstream has as an input too: rows of the source table for `pubchem`, and the `src_id` values of the release for `chembl`.
Every source table in the vectors is synthetic and holds a few rows.
A vector that holds copies of one annotation gives every annotation what the `pubchem` rule on copies compares: its other hashed values, as `hashed`, and its license keys, as `license_keys`.
The columns of both are the file's own, because this document defines neither.
Two `hashed` objects agree when their canonical JSON is equal (section 2.3), so the numbers `1` and `1.0` are one value there.
For those vectors the canonical bytes are the canonical JSON of a small result value.
Its shape is stated under `conventions.result_objects` in the file.
It belongs to the vector file and is not part of the lock format.
The result of a normalized `pubchem` selection holds what the recipe decides (section 11.4 rule 3).
Its bioactivity part therefore has a member `requested`, the normalized AIDs, in place of `entries` and `missing`, which upstream decides.
No lock has a member `requested`.
A vector of the accounting in which upstream serves something from which no lock can be made has the result `{"outcome": "upstream_failure"}`.
An upstream failure is not a condition of section 1.5, so such a vector is an accepted vector with that result, and not a rejected one.

A file that is too long to write out is given in a short form.
`lock_file_repeat` and `recipe_file_repeat` are `{byte_hex, count}`: the file is the byte that `byte_hex` spells, repeated `count` times.
`lock_file_parts` is an array of `{text, count}`: the file is the ASCII bytes of each `text` repeated `count` times, in the order of the array.

**How this document cites vectors.**
A line that begins with `Vectors:` or `Vector:` cites vectors.
Each token in backticks on such a line is the `id` of a vector, or a pattern in which `*` stands for any run of characters.
Every vector is cited on such a line under the heading of the section that its `section` member names.
This form is fixed, and later drafts keep it, so a tool may rely on it.

The file is ASCII.
Characters outside ASCII appear as JSON escapes.
All record values are synthetic: identifiers follow real grammars, and no value is a statement about a real upstream record.
The transform IDs, `_id` prefixes, and license facts in the vectors are illustrative.

### A.2 How the Vectors Were Generated and Checked

The vector generator uses the Python standard library only.
It implements the rules of this document a second time, including its own RFC 8785 serializer, and never imports provsnap.
It then checks its work in four ways and fails on any disagreement:

1. `rfc8785`, when installed, serializes every canonical JSON value again.
2. The `sha256sum` command hashes the canonical bytes of every accepted vector from files, and the raw bytes behind every `raw_sha256` and registry digest.
3. Every Merkle root is rebuilt node by node, by a second algorithm, with `sha256sum` as its only hash function.
4. Published values are compared: 24 number samples of RFC 8785 Appendix B, the two example objects of RFC 8785, and the eight roots of the Certificate Transparency reference test data.

The 24 number samples and the eight-leaf root come from earlier prototypes of the design.
The roots for one to seven leaves and the two RFC 8785 example objects were entered from memory, without network access.
Every one of them equals what the program computes.
A reader can compare them against RFC 8785 and against the Certificate Transparency reference test data.

The program also checks this document against the vectors: every vector is cited under the section it tests, every digest printed here occurs in the file, and section 1.5 lists exactly the error conditions that the vectors exercise.
It writes the same file, byte for byte, under Python 3.12 and under Python 3.15, which shows that the vectors do not depend on the interpreter's version or on its Unicode tables.

### A.3 Independent Checks of This Document

While this document was drafted, it was checked in three ways.

- **Implementations from the text alone.**
  Twice, an implementer who was given a draft of this document and its vector file, and nothing else, wrote an independent verifier.
  Each one reproduced every vector of its draft.
  The ambiguities and the errors that the implementers reported are resolved in this text.
- **Reviews against the design records.**
  Independent reviewers compared drafts with the project's design records, regenerated the vectors byte for byte, and ran the commands of Appendix B.
- **Differential tests.**
  The product, an independent verifier, and the vector generator were run against one another on several hundred thousand random inputs.
  No two of them disagreed on a byte or on a digest.
  The tests showed rules that an earlier draft had left open, and this document now states them.

**What has not been checked independently.**
The vectors that the most recent draft added have been through the generator's own cross-checks (Appendix A.2), and through no other implementation yet.
An independent verifier and the product reproduce the vectors of every earlier draft.

## Appendix B. Vectors to Check by Hand

These 23 vectors are marked `hand_check`.
Each command prints the digest to compare.
A `printf '%s'` line hashes the text between the quotes exactly.
An `unhex` line hashes the bytes that the hexadecimal digits spell, for bytes that are not printable.
For each vector, first check that the bytes are what the cited section says they should be, and then that the digest matches.
Every command was run in bash and in zsh, and printed the expected digest.

```sh
unhex() { printf '%b' "$(printf '%s' "$1" | sed 's/../\\x&/g')"; }   # hex text to bytes (bash or zsh)

# num-rfc8785-b15 (section 2.3.2)
printf '%s' '1e+21' | sha256sum
#   expect 241c4643fa70b1dcde1205b71be4e3bebb17e9f880c8e1a33d0ead6c27271d3c
# num-float-1.0 (section 2.3.2)
printf '%s' '1' | sha256sum
#   expect 6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b
# num-float-negative-zero (section 2.3.2)
printf '%s' '0' | sha256sum
#   expect 5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9
# num-int-2pow53-rejected (section 2.3.2)
#   rejected with canonical.integer_out_of_domain: there is no digest to compute
# num-float-nan-rejected (section 2.3.2)
#   rejected with canonical.float_not_finite: there is no digest to compute
# str-source-text-number (section 2.3.3)
printf '%s' '"314.06128010"' | sha256sum
#   expect c66cb9342a5f4edf07d052c33c162e16d11420b807427d82486edd8fa9196b25
# str-nfd-e-acute-not-normalized (section 2.2)
unhex 2265cc8122 | sha256sum
#   expect 3d68ce21f2899a475713cdbe7562ba9bdb6b1dfde8af1f221bdff4a0935b53b2
# val-null (section 3.2)
printf '%s' 'null' | sha256sum
#   expect 74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b
# val-date32 (section 2.4)
printf '%s' '"2021-09-29"' | sha256sum
#   expect c3e9e89d63092d496492e1d270f162fb60b204f3b86cd4ee616d27e4b40a5e12
# val-list-int (section 3.2)
printf '%s' '[9606,10090]' | sha256sum
#   expect 0a582de4b2a83536efcc5c86ba51f856409557c189ef964fb86ea29d97c82652
# schema-entries (section 5.5)
printf '%s' '{"fields":[{"hashed":true,"name":"_id","nullable":false,"role":"key","type":"string"},{"accession":true,"basis":"initial release date of the entry","bound":"exact","hashed":true,"name":"_public_on","nullable":true,"role":"date.public","type":"date32"},{"hashed":true,"name":"_public_precision","nullable":false,"role":null,"type":"string"},{"basis":"deposit date of the entry","bound":"exact","hashed":true,"name":"deposited_on","nullable":true,"role":"date.deposited","type":"date32"},{"hashed":true,"name":"title","nullable":true,"role":null,"type":"string"}]}' | sha256sum
#   expect d0a7bd2334a167c8230510e176a4a03ef37922699c87d3b3931d90cbc518489d
# rec-compound (section 4.3)
printf '%s' '{"_id":"pubchem.compound:10","_public_on":"2005-03-26","_public_precision":"day","charge":0,"exact_mass":"30.04690","smiles":"CC","xlogp":1.8}' | sha256sum
#   expect 23896d682ffb2fd902c4bda9049cc1348d0de43725d309da0c499c99cff9e36c
# mth-ct-8 (section 6.2)
unhex 01d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b76b47aaf29ee3c2af9af889bc1fb9254dabd31177f16232dd6aab035ca39bf6e4 | sha256sum
#   expect 5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328
# root-data-0 (section 6.3)
printf '%s' '' | sha256sum
#   expect e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
# root-data-3 (section 6.3)
unhex 014182ceb324b5c30bc36ec75191d8aa63c72aaf6d218a06bb3d62d9fa3c4ae0b5f2ace76a26eb37fa8a1a2cbdced564cf4e780bf8781927d200111c35116d111a | sha256sum
#   expect 502467397b466262387fb9259d86afceceef6e2fdadb098fcea9eb8728bb44f3
# root-license-entries (section 6.4)
unhex 011d7615692550341590b9f6d35d384016d1ee28b82fb4be52a6759eae41688117f8a87c194394588cc1cfefb7d835bd8b3e55f0a291cdc03021b98d547833477f | sha256sum
#   expect c08abd811cab744f4231771a7f1e29f3fc6f984be652051d6748eba94ffb8385
# seq-canonical (section 7.1)
printf '%s' 'MQIFVKTLTG' | sha256sum
#   expect aef30a9dda76399edc3db77708a9ac05f27b8d4e26216dae5c879ac3583de511
# seq-lowercase-accepted (section 7.1)
printf '%s' 'MQIFVKTLTG' | sha256sum
#   expect aef30a9dda76399edc3db77708a9ac05f27b8d4e26216dae5c879ac3583de511
# seq-parenthesized-residue-rejected (section 7.1)
#   rejected with sequence.invalid_character: there is no digest to compute
# art-gzip-single-member (section 8.2)
unhex 41544f4d2031204e0a41544f4d20322043410a | sha256sum
#   expect 4fe6bc2459a2cbc3d271d721a14608778db42a198b22ce2e157cb676bae65db4
# art-gzip-truncated-rejected (section 8.3)
#   rejected with artifact.gzip_invalid: there is no digest to compute
# lock-minimal-snapshot-id (section 10.1)
printf '%s' '{"artifacts":[],"name":"empty","parents":["sha256:0000000000000000000000000000000000000000000000000000000000000000"],"record_sets":[],"sources":[],"version":"1"}' | sha256sum
#   expect 717a99e98a4087ce589cd0a59ed32f49743c5fdc2c1b01e0d9d8992c39ab8c89
# lock-minimal-context-changed (section 10.3)
printf '%s' '{"artifacts":[],"name":"empty","parents":["sha256:0000000000000000000000000000000000000000000000000000000000000000"],"record_sets":[],"sources":[],"version":"1"}' | sha256sum
#   expect 717a99e98a4087ce589cd0a59ed32f49743c5fdc2c1b01e0d9d8992c39ab8c89
```

For a Merkle vector the command above hashes only the last node.
Every node can be checked in the same way.
For `root-data-3`:

```sh
# root-data-3: 3 leaves. A leaf hash is SHA-256(0x00 || leaf data).
{ printf '\000'; printf '%s' '["demo.item:1","sha256:9a521f092acf9ea491c75768722bb3e3a87748e3273b3164f4b9d6ea7ad87869"]'; } | sha256sum
#   leaf 0: expect d1a97d946646ec896b1b37eb784eaac2626b6cf3fefe4ca4b24049cc22b84d17
{ printf '\000'; printf '%s' '["demo.item:2","sha256:e731dbafe4061f37e96667a703f8d96d68573cb5a4466684f4e38459a05943a6"]'; } | sha256sum
#   leaf 1: expect c8debe42c461060db06b1406a57a07bc4badc0cbb4c278aa99583b842c9fdfb5
# node over leaves 0 to 1: SHA-256(0x01 || left || right)
unhex 01d1a97d946646ec896b1b37eb784eaac2626b6cf3fefe4ca4b24049cc22b84d17c8debe42c461060db06b1406a57a07bc4badc0cbb4c278aa99583b842c9fdfb5 | sha256sum
#   expect 4182ceb324b5c30bc36ec75191d8aa63c72aaf6d218a06bb3d62d9fa3c4ae0b5
{ printf '\000'; printf '%s' '["demo.item:3","sha256:0a2e8e2eb1d56412c0d7d63190b7c57114df83e9658c5ee874b8374dd271c1b8"]'; } | sha256sum
#   leaf 2: expect f2ace76a26eb37fa8a1a2cbdced564cf4e780bf8781927d200111c35116d111a
# node over leaves 0 to 2: SHA-256(0x01 || left || right)
unhex 014182ceb324b5c30bc36ec75191d8aa63c72aaf6d218a06bb3d62d9fa3c4ae0b5f2ace76a26eb37fa8a1a2cbdced564cf4e780bf8781927d200111c35116d111a | sha256sum
#   expect 502467397b466262387fb9259d86afceceef6e2fdadb098fcea9eb8728bb44f3
```

## Appendix C. Example Locks (Informative)

The smallest valid lock (vector `lock-minimal-snapshot-id`):

```json
{
  "lock_version": 1,
  "snapshot_id": "sha256:717a99e98a4087ce589cd0a59ed32f49743c5fdc2c1b01e0d9d8992c39ab8c89",
  "licensing_id": "sha256:fd83c0e4d1bd7ffb0dd407cd93f9e29739fd8d59782b226c1549c4b990a11842",
  "content": {
    "name": "empty",
    "version": "1",
    "parents": [
      "sha256:0000000000000000000000000000000000000000000000000000000000000000"
    ],
    "sources": [],
    "artifacts": [],
    "record_sets": []
  },
  "licensing": {
    "registry": {
      "version": "1",
      "sha256": "sha256:b6c238f698c99bcd0b43adfe67449ef3e7b8b3e2b1fee8ff62157291e739fc24"
    },
    "record_sets": [],
    "verdict": {
      "verdict": "ok",
      "commercial_use": "allowed",
      "share_alike": "not_required",
      "reason_codes": []
    }
  },
  "context": {
    "created_at": "2026-11-28T00:00:00Z",
    "tool": {
      "name": "provsnap",
      "version": "0.1.0"
    },
    "adapters": [],
    "environment": {
      "python": "3.12.16",
      "pyarrow": "26.0.1",
      "sqlite": "3.54.1",
      "platform": "linux-64"
    },
    "retrieval_manifest": null,
    "retrievals": []
  }
}
```

A complete lock (vector `lock-snapshot-id`).
Its roots, schema hashes, license roots, and artifact digest are the outputs of other vectors, which the vector lists.

```json
{
  "lock_version": 1,
  "snapshot_id": "sha256:6f4304b26c4bc485b57ff5e607a64e58940f6c1cf32f199013efb940079d3979",
  "licensing_id": "sha256:31a9b9f0a3ef3d69f6a4b43ef889423894bfca872d3768f86a72589d45710380",
  "content": {
    "name": "egfr-affinity",
    "version": "0.1.0",
    "parents": [],
    "sources": [
      {
        "id": "chembl",
        "pin": {
          "kind": "release",
          "as_of": null,
          "release": "37"
        },
        "select": {
          "ids": null,
          "missing": [],
          "record_sets": [
            "egfr_activities"
          ],
          "window": {
            "role": "date.public",
            "since": null,
            "before": "2021-10-01",
            "closed": null,
            "excluded": {
              "imprecise": 1,
              "undated": 1
            }
          },
          "options": {
            "queries": [
              {
                "name": "egfr_activities",
                "sql": "-- synthetic query; the comment holds one non-ASCII character: µ\nSELECT a.activity_id, a.standard_relation, a.standard_value, d.year\nFROM activities a JOIN docs d USING (doc_id)\nWHERE a.tid = 9\nORDER BY a.activity_id\n",
                "id_prefix": "chembl.activity",
                "key": [
                  "activity_id"
                ],
                "public_year": "year",
                "source_column": null,
                "sources": {
                  "exclude": null,
                  "include": null
                },
                "columns": [
                  {
                    "name": "activity_id",
                    "type": "int",
                    "nullable": false,
                    "hashed": true,
                    "role": null
                  },
                  {
                    "name": "standard_relation",
                    "type": "string",
                    "nullable": true,
                    "hashed": true,
                    "role": null
                  },
                  {
                    "name": "standard_value",
                    "type": "float64",
                    "nullable": true,
                    "hashed": true,
                    "role": null
                  },
                  {
                    "name": "year",
                    "type": "int",
                    "nullable": true,
                    "hashed": true,
                    "role": null
                  }
                ]
              }
            ]
          }
        }
      },
      {
        "id": "pubchem",
        "pin": {
          "kind": "rolling",
          "as_of": null,
          "release": null
        },
        "select": {
          "ids": [
            "10",
            "2",
            "7",
            "999999999"
          ],
          "missing": [
            {
              "id": "999999999",
              "reason": "not_found"
            }
          ],
          "record_sets": [
            "compounds"
          ],
          "window": null,
          "options": {
            "assays": null,
            "compounds": {
              "all_headings": false,
              "headings": []
            },
            "headings": null,
            "registry": null
          }
        }
      },
      {
        "id": "rcsb",
        "pin": {
          "kind": "as_of",
          "as_of": "2026-11-25",
          "release": "2026_47"
        },
        "select": {
          "ids": [
            "pdb_00001abc",
            "pdb_00001hhb",
            "pdb_00002def",
            "pdb_00003ghi"
          ],
          "missing": [
            {
              "id": "pdb_00001hhb",
              "reason": "removed"
            },
            {
              "id": "pdb_00003ghi",
              "reason": "outside_window"
            }
          ],
          "record_sets": [
            "entries",
            "files"
          ],
          "window": {
            "role": "date.public",
            "since": "2019-01-01",
            "before": "2021-10-01",
            "closed": true,
            "excluded": {
              "imprecise": 0,
              "undated": 0
            }
          },
          "options": {
            "files": [
              "mmcif"
            ]
          }
        }
      }
    ],
    "artifacts": [
      {
        "source": "chembl",
        "name": "chembl_37_sqlite.tar.gz",
        "content_sha256": "sha256:5af70206ec6b7b1749a21bb14b5f53c1f797768d46204d9ed748608392816c8b"
      }
    ],
    "record_sets": [
      {
        "name": "chembl.egfr_activities",
        "tier": "exact",
        "records": 1,
        "schema_sha256": "sha256:cf1bc0bff3489906b0bd6784d36d5b0f03663e3728ea433687771d027423f3c1",
        "root_sha256": "sha256:4e1a58c929ee304c4ead2910a0708216ba7964fa1374ba597b3f42d84d7e4387",
        "inputs": "listed",
        "derived_from": [
          {
            "kind": "artifact",
            "digest": "sha256:5af70206ec6b7b1749a21bb14b5f53c1f797768d46204d9ed748608392816c8b"
          }
        ],
        "transform": {
          "id": "chembl.sqlite.query",
          "version": 1,
          "params": {},
          "seed": null,
          "tools": []
        },
        "recompute": "exact",
        "excluded": null
      },
      {
        "name": "pubchem.compounds",
        "tier": "forward",
        "records": 3,
        "schema_sha256": "sha256:720dab58199345b11e847934f16b4e6cb67be0294b11ce447b6dc1ed4bace5f5",
        "root_sha256": "sha256:85932d114c1594dad2bf93fe361fe9e07b7551ed20877b4f4cb39cc8869f5073",
        "inputs": "observed",
        "derived_from": [],
        "transform": {
          "id": "pubchem.pugrest.normalize",
          "version": 1,
          "params": {},
          "seed": null,
          "tools": []
        },
        "recompute": "exact",
        "excluded": null
      },
      {
        "name": "rcsb.entries",
        "tier": "forward",
        "records": 2,
        "schema_sha256": "sha256:d0a7bd2334a167c8230510e176a4a03ef37922699c87d3b3931d90cbc518489d",
        "root_sha256": "sha256:e05deec05ada9cbf48b1d73e8e7bfaa37944a5258d9207300947474805fcdfb5",
        "inputs": "observed",
        "derived_from": [],
        "transform": {
          "id": "rcsb.graphql.normalize",
          "version": 1,
          "params": {},
          "seed": null,
          "tools": []
        },
        "recompute": "exact",
        "excluded": null
      },
      {
        "name": "rcsb.files",
        "tier": "membership",
        "records": 2,
        "schema_sha256": "sha256:0f02bfb2af495c8444c09b93f38c72bcd55244357f5ba8654d65219353d9de23",
        "root_sha256": "sha256:c3766511e54f24b03aafa2235dba5a5bbbe32ca204c9078314f1ec81d7797ef5",
        "inputs": "observed",
        "derived_from": [],
        "transform": {
          "id": "rcsb.files.describe",
          "version": 1,
          "params": {},
          "seed": null,
          "tools": []
        },
        "recompute": "exact",
        "excluded": null
      }
    ]
  },
  "licensing": {
    "registry": {
      "version": "2026.11.0",
      "sha256": "sha256:7b9e6c851cf1dbb6aec6a89e23bf97157c84ee2ecac01efbb4fbda621dc4b8cf"
    },
    "record_sets": [
      {
        "name": "chembl.egfr_activities",
        "license_root_sha256": "sha256:fec3499783bc7ddc0fee102dbeed0e9b9ad041b9a3e7b15e21e2e37bbfecbf46",
        "licenses": {
          "CC-BY-SA-3.0": 1
        }
      },
      {
        "name": "pubchem.compounds",
        "license_root_sha256": "sha256:9a39b817a2eea5963d0c65881c1f6309b2b9183e87c597de945ee9a96f8156ea",
        "licenses": {
          "LicenseRef-NCBI-public-domain": 3
        }
      },
      {
        "name": "rcsb.entries",
        "license_root_sha256": "sha256:c08abd811cab744f4231771a7f1e29f3fc6f984be652051d6748eba94ffb8385",
        "licenses": {
          "CC0-1.0": 2
        }
      },
      {
        "name": "rcsb.files",
        "license_root_sha256": "sha256:c615e29e5823ff5f11dbfe9497c3e30a5e1d8b3e79900f9c1df7d44d1b64f0f4",
        "licenses": {
          "CC0-1.0": 2
        }
      }
    ],
    "verdict": {
      "verdict": "ok-with-obligations",
      "commercial_use": "allowed",
      "share_alike": "required",
      "reason_codes": [
        "attribution_required",
        "share_alike_required"
      ]
    }
  },
  "context": {
    "created_at": "2026-11-28T03:14:15Z",
    "tool": {
      "name": "provsnap",
      "version": "0.1.0"
    },
    "adapters": [
      {
        "id": "chembl",
        "distribution": "provsnap",
        "version": "0.1.0"
      },
      {
        "id": "pubchem",
        "distribution": "provsnap",
        "version": "0.1.0"
      },
      {
        "id": "rcsb",
        "distribution": "provsnap",
        "version": "0.1.0"
      }
    ],
    "environment": {
      "python": "3.12.16",
      "pyarrow": "26.0.1",
      "sqlite": "3.54.1",
      "platform": "linux-64"
    },
    "retrieval_manifest": {
      "name": "retrievals.parquet",
      "rows": 9,
      "sha256": "sha256:abababababababababababababababababababababababababababababababab"
    },
    "retrievals": [
      {
        "source": "chembl",
        "started_at": "2026-11-28T03:00:00Z",
        "finished_at": "2026-11-28T03:10:00Z",
        "upstream_state": null
      },
      {
        "source": "pubchem",
        "started_at": "2026-11-28T03:10:01Z",
        "finished_at": "2026-11-28T03:10:09Z",
        "upstream_state": null
      },
      {
        "source": "rcsb",
        "started_at": "2026-11-28T03:10:10Z",
        "finished_at": "2026-11-28T03:10:20Z",
        "upstream_state": "2026_47"
      }
    ]
  }
}
```

The `select` object of a `pubchem` source whose selection has all three parts (vector `lock-pubchem-parts`).
Compound 1000 and assay 1000 stand in lists of their own.

```json
{
  "ids": [
    "2244",
    "3672"
  ],
  "missing": [
    {
      "id": "3672",
      "reason": "not_found"
    }
  ],
  "record_sets": [
    "annotation_compound_links",
    "annotations",
    "bioactivities",
    "bioactivity_compound_links",
    "bioactivity_summaries",
    "bioactivity_target_links",
    "compounds"
  ],
  "window": null,
  "options": {
    "assays": {
      "entries": [
        {
          "aid": "1000",
          "version": 1,
          "revision": 2
        },
        {
          "aid": "485290",
          "version": 1,
          "revision": 1
        },
        {
          "aid": "52",
          "version": 3,
          "revision": 1
        }
      ],
      "sources": {
        "exclude": [
          "ChEMBL"
        ],
        "include": null
      },
      "missing": [
        {
          "id": "66438",
          "reason": "excluded_source"
        },
        {
          "id": "999999999",
          "reason": "not_found"
        }
      ]
    },
    "compounds": {
      "all_headings": false,
      "headings": [
        {
          "heading": "LogP",
          "heading_type": "Compound",
          "sources": {
            "exclude": null,
            "include": null
          },
          "labels": null
        }
      ]
    },
    "headings": {
      "entries": [
        {
          "heading": "Solubility",
          "heading_type": "Compound",
          "sources": {
            "exclude": null,
            "include": null
          },
          "labels": [
            "CC0-1.0"
          ]
        },
        {
          "heading": "Toxicity Summary",
          "heading_type": "Compound",
          "sources": {
            "exclude": null,
            "include": [
              "11933"
            ]
          },
          "labels": null
        }
      ],
      "linked_compounds": true,
      "missing": [
        {
          "id": "1000",
          "reason": "not_found"
        }
      ]
    },
    "registry": {
      "version": "2026.11.0",
      "sha256": "sha256:7b9e6c851cf1dbb6aec6a89e23bf97157c84ee2ecac01efbb4fbda621dc4b8cf"
    }
  }
}
```

One query of a `chembl` source that states a source filter (vector `lock-chembl-source-filter`).
Only two of its five columns are shown here.

```json
{
  "name": "other_activities",
  "sql": "SELECT a.activity_id, a.src_id, a.standard_relation, a.standard_value, d.year\nFROM activities a JOIN docs d USING (doc_id)\nORDER BY a.activity_id\n",
  "id_prefix": "chembl.activity",
  "key": [
    "activity_id"
  ],
  "public_year": "year",
  "source_column": "src_id",
  "sources": {
    "exclude": [
      "37",
      "38",
      "9"
    ],
    "include": null
  },
  "columns": [
    {
      "name": "activity_id",
      "type": "int",
      "nullable": false,
      "hashed": true,
      "role": null
    },
    {
      "name": "src_id",
      "type": "int",
      "nullable": true,
      "hashed": true,
      "role": null
    }
  ]
}
```

## Appendix D. Common Mistakes (Informative)

- Sorting `_id` values or selection IDs as numbers.
  They are sorted as bytes.
- Concatenating Merkle nodes as hexadecimal text, leaving out the `0x00` and `0x01` bytes, or duplicating the last leaf of an odd level.
- Writing a record hash into a leaf without its `sha256:` prefix.
- Leaving a null member out of a record object.
- Hashing a `float64` through a language's default number formatting.
  Only the RFC 8785 form is valid; 1.0 is `1`.
- Formatting a number into a `string` column, or parsing a `string` column into a number.
- Normalizing Unicode, trimming whitespace, or changing case with a function that reads Unicode tables.
- Computing an ID over the text of the lockfile, or over a model that fills in defaults.
- Decoding only the first member of a gzip file, or accepting a truncated one.
- Putting a time, a URL, or a tool version into `content`.
- Leaving a limit of section 11.1 rule 7 to a TOML library.
  A library may read a later TOML, cap the parts of a key at a setting of its interpreter, or recurse as deep as the text nests.
  The rule decides each case from the text, before the library reads it.
- Counting a dot inside a quoted key as a join between two parts, or adding the parts of a table header to the parts of a key under it.
- Reading a recipe as text with the line endings of the platform, so that a carriage return alone ends a line.
- Listing an assay or a linked compound of a `pubchem` selection in `select.missing`.
  Each part accounts for its own IDs, and compound 1000 is not assay 1000 (section 9.4 rule 7).
- Reading an empty list of labels, or of a source filter, as no restriction, or folding the case of a heading or of a DSN.
- Recording the display name of a `pubchem` source in a lock, or comparing an annotation's `SourceName` with a filter without mapping it to its DSN.
- Comparing two copies of a `pubchem` annotation by their source and their license alone, and not by every hashed value and by their license keys.
- Requiring the registry of a label restriction to equal `licensing.registry`.
- Giving the bytes of a lockfile to a JSON parser that detects their encoding, so that a file in UTF-16 is read (section 13.1).
- Converting a number token of a lockfile before testing it, so that `1e400` becomes an infinity, or an integer of thousands of digits fails in the conversion.
- Decoding or parsing a recipe file before testing its size (section 11.1 rule 7).
- Building a path from a filename of a lock before the whole lock has been read, or rejecting every name that starts with a full stop (section 9.6).

## Appendix E. Traceability

The working draft of this document maps each of the project's design records to the sections that follow from it.
That map names records that are not part of this document, so it is not reproduced here.
Section 15 lists every choice that those records left to this document.

## Appendix F. References

- RFC 2119 and RFC 8174: key words for requirement levels.
- RFC 3629: UTF-8.
- RFC 8259: the JSON data interchange format.
- RFC 8785: the JSON Canonicalization Scheme.
- ECMA-262: the ECMAScript language specification, `Number::toString`.
- IEEE 754-2019: floating-point arithmetic.
- FIPS 180-4: the Secure Hash Standard (SHA-256).
- RFC 6962, section 2.1: the Merkle Tree Hash.
- RFC 1951 and RFC 1952: DEFLATE and the gzip file format.
- RFC 3986, section 2.1: percent-encoding.
- RFC 3339: date and time on the Internet, for the timestamps in the vectors of section 12.1 and for the dates and times of a TOML text (section 11.1).
- TOML v1.0.0, for the syntax of a recipe (section 11.1), and the changelog of TOML v1.1.0, for what it added.
- The SPDX license list and the SPDX `LicenseRef-` syntax.
- The Apache Arrow columnar format, for the logical types named in section 3.1.

## Appendix G. Diff of Two Snapshots (Informative)

No digest covers the result of a diff, so this document does not fix its form.
This appendix records the categories that provsnap's diff uses, so that reports and other tools name the same things.
The API reference of provsnap is the authority for the types.

### G.1 Two Locks Without Indexes

Two locks are compared by their IDs, then by the names of their record sets, then record set by record set.

| Level | Category | Meaning |
| --- | --- | --- |
| Snapshot | `equal` | The same `snapshot_id` and the same `licensing_id`. |
| Snapshot | `license_only` | The same `snapshot_id` and another `licensing_id`: the same data under another license assessment (section 10.3). |
| Snapshot | `content` | Another `snapshot_id`. |
| Record-set name | added, removed | The name is in the new lock only, or in the old lock only. |
| Record set in both | `schema` | `schema_sha256` differs. |
| Record set in both | `data` | `schema_sha256` is equal and `root_sha256` differs. |
| Record set in both | `license_only` | Only `license_root_sha256` differs: the same records under other licenses. |
| Record set in both | `equal` | All three digests are equal, and so is the record-set digest (section 6.5). |

When more than one digest of a record set differs, the first category that applies names the change: schema, then data, then license.
A schema change comes first because record hashes under two schema descriptions cannot be compared.
A data change comes before a license change because added and removed records change both roots.

A diff does not name a change of tier, transform, pin, or selection.
Such a change shows only as another `snapshot_id`.

### G.2 Two Indexes of One Record Set

With both indexes of a record set, the diff lists `_id` values, each list in byte order:

| List | Holds |
| --- | --- |
| added | The `_id` values in the new index only. |
| removed | The `_id` values in the old index only. |
| shared | The `_id` values in both. |
| changed | The shared ones with another `_record_sha256`. |
| relicensed | The shared ones with another `_license`. |
| license-only | The shared ones with the same `_record_sha256` and another `_license`. |

The last three are subsets of shared, and license-only is the part of relicensed that is outside changed.
A record whose record hash and license both changed is in changed and in relicensed, and not in license-only.

Records are matched by record-set name and `_id`.
A record of one record set is never compared with a record of another.

### G.3 Checks That a Diff Makes

Three checks are normative.
Section 10.3 rule 5 states the first: two locks with one ID that differ in what the ID covers are rejected (`lock.snapshot_id_mismatch`, `lock.licensing_id_mismatch`).
Section 6.1 states the other two.
Each index is read in one pass and must be in strictly ascending `_id` byte order (`index.unsorted`, `record.duplicate_id`; rule 5).
Each index must agree with the lock it is presented with (`index.lock_mismatch`; rule 6).
Beyond these, a diff must treat a record set whose indexes it was not given as unknown at the record level, never as a record set with no changes.
