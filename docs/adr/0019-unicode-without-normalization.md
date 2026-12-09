# ADR 0019: Unicode Without Normalization

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

We hash every string with exactly the code points the provider sent: provsnap applies no Unicode normalization form, and the pure core calls no function that reads the interpreter's Unicode tables.
Strings must be valid Unicode, with one stated repair for PubChem annotation pages, and column names, role names, `_id` values, license IDs, and the recipe's `name` are ASCII, each with a stated grammar.
The main reason is that Python ships a new Unicode database with almost every minor release, so any rule that reads those tables would make a digest depend on the interpreter.
Hashing what the provider sent is also the only rule under which a hash describes what the provider published.

## Context and Problem Statement

Strings from providers enter record hashes ([ADR 0020](0020-record-hash-coverage.md)), so any rule that rewrites a string changes a digest.
Unicode normalization and case mapping read the interpreter's Unicode tables, and those tables change between Python versions.
Python's `str.lower()` and `str.upper()` follow "section 3.13 ‘Default Case Folding’ of the Unicode Standard", and `str.isspace()` and `str.isalpha()` are defined by the Unicode character database ([Python 3.12 built-in types](https://docs.python.org/3.12/library/stdtypes.html)).
We support Python 3.12 to 3.15 ([ADR 0007](0007-supported-platforms-and-python-versions.md)), and each of those four releases carries a different version of the Unicode Character Database:

| Python | Unicode Character Database | Source |
| --- | --- | --- |
| 3.12 | 15.0.0 | [Python 3.12 `unicodedata` documentation](https://docs.python.org/3.12/library/unicodedata.html) |
| 3.13 | 15.1.0 | [Python 3.13 `unicodedata` documentation](https://docs.python.org/3.13/library/unicodedata.html) |
| 3.14 | 16.0.0 | [Python 3.14 `unicodedata` documentation](https://docs.python.org/3.14/library/unicodedata.html) |
| 3.15 | 17.0.0 | [Python 3.15 `unicodedata` documentation](https://docs.python.org/3.15/library/unicodedata.html) |

The [What's New pages for 3.13, 3.14, and 3.15](https://docs.python.org/3.13/whatsnew/3.13.html) each record the update of the database.

Unicode's own stability promises do not cover this case.
The Unicode Standard Annex on normalization forms ([UAX #15](https://www.unicode.org/reports/tr15/tr15-58.html)), section 3, guarantees that normalizing a string gives the same result on any version "as long as the string contains only assigned characters according to both versions".
A code point that is unassigned in the older version has a canonical combining class of zero there (UAX #15, section 11.3), and "Once a character is assigned, its canonical combining class will not change" ([Unicode Character Encoding Stability Policies](https://www.unicode.org/policies/stability_policy.html)).
So a string that holds a character newer than the interpreter's tables can normalize one way on an old interpreter and another way on a new one.
The same policy allows a new case pair to form when "a new uppercase character for an existing lowercase character" is added, so `upper()` can change for a letter that has existed for decades.

Prototypes on 2026-11-27 showed the effect:

- The Normalization Form C (NFC) of `x` followed by `U+0301` and `U+1E5EF` is unchanged on Python 3.12 and reordered on 3.15.
  `U+1E5EF` was assigned in Unicode 16.0 with combining class 220 ([DerivedAge.txt 16.0.0](https://www.unicode.org/Public/16.0.0/ucd/DerivedAge.txt), [UnicodeData.txt 16.0.0](https://www.unicode.org/Public/16.0.0/ucd/UnicodeData.txt)), so Python 3.14 behaves like 3.15 here.
- `str.upper()` leaves `U+019B` unchanged on 3.12 and maps it to `U+A7DC` on 3.15.
  [UnicodeData.txt 15.1.0](https://www.unicode.org/Public/15.1.0/ucd/UnicodeData.txt) gives `U+019B` no uppercase mapping, and Unicode 16.0 adds `U+A7DC` and maps `U+019B` to it.

Provsnap's design plan put the same tables into the sequence digest: it took the residue letters in uppercase with all whitespace removed, which in Python means `str.upper()` and `str.split()`, and both read those tables.

Prototypes on the same day also tested invalid text:

- The default `validate()` of `pyarrow` does not catch invalid UTF-8 in a string column, while `validate(full=True)` does.
  The [pyarrow documentation](https://arrow.apache.org/docs/python/generated/pyarrow.Array.html) says only that the default runs "cheap validation checks" and `full=True` runs "thorough validation checks (potentially O(n))".
  The UTF-8 check itself appears in the [Arrow C++ validation source](https://raw.githubusercontent.com/apache/arrow/apache-arrow-26.0.1/cpp/src/arrow/array/validate.cc), where it runs only `if (full_validation)`.
- The `rfc8785` library raises a bare `UnicodeEncodeError` on a lone surrogate in an object key.
  Its documentation says that "All APIs raise `rfc8785.CanonicalizationError` or a subclass on serialization failures" ([the `rfc8785.py` README](https://raw.githubusercontent.com/trailofbits/rfc8785.py/main/README.md)), so this path is outside its documented contract.

Providers also send text that is not valid UTF-8.
Our probes of PubChem on 2026-11-29 found pages of the `Optical Rotation` and `HPLC` headings labeled UTF-8 but holding raw Latin-1 bytes, and five pages of `ATC Code` holding Windows-1252 bytes in one source's strings.
A strict UTF-8 decoder rejects each such page whole, so under a rule of typed errors alone a selection of those headings could never complete ([ADR 0035](0035-pubchem-fetch-paths.md)).

RFC 8785, the JSON Canonicalization Scheme (JCS), which provsnap uses for every canonical JSON text ([ADR 0018](0018-canonical-json-and-number-domain.md)), takes the same position on normalization.
Its section 3.1 says of normalization that "JCS-compliant string processing does not take this into consideration" and that "all components involved in a scheme depending on JCS MUST preserve Unicode string data 'as is'".
Its section 3.2.2.2 requires an implementation to terminate with an error on a lone surrogate ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785.txt)).

## Decision Drivers

- A digest must be the same on every supported interpreter, whatever its Unicode version.
- A record hash must describe what the provider published, not what provsnap thinks the provider meant.
- Invalid text must fail where it enters, with a typed error, and never reach a hash.
- The rule must be one that a verifier written in another language can reproduce without a Unicode library.
- The rule must be enforceable by a test, not only by review.
- Identifiers that provsnap defines must be easy to type, compare, and sort by bytes.

## Prior Art and Market

Systems that compare strings for identity have taken three positions: normalize to a fixed old Unicode version, normalize with the current version and reject what it cannot know, or compare exactly.

| System | What it does with Unicode | What went wrong, or what it costs |
| --- | --- | --- |
| Stringprep and IDNA2003 | Fixed to Unicode 3.2 | [RFC 8264](https://www.rfc-editor.org/rfc/rfc8264.txt) names this as Stringprep's main weakness: it "was tied to Unicode version 3.2". |
| IDNA2008 | Decoupled from any one Unicode version; unassigned code points are prohibited | [RFC 5894](https://www.rfc-editor.org/rfc/rfc5894.txt) says IDNA2003 "used Unicode version 3.2 only" and that its case folding of Eszett and final sigma loses information ("Neither of these mappings is reversible"). The Unicode Technical Standard on IDNA compatibility processing ([UTS #46](https://www.unicode.org/reports/tr46/tr46-36.html)) lists `faß.de` resolving to different names under the two. |
| PRECIS (RFC 8264, RFC 8265) | NFC and case mapping for usernames; NFC with no case mapping for passwords | [RFC 8264](https://www.rfc-editor.org/rfc/rfc8264.txt), section 13.4, says changes between Unicode versions "can result in instability of PRECIS categories", and its section 11.1 asks IANA not to update the derived-property registry for now. |
| RFC 8785 (JCS) | No normalization; strings preserved "as is" | Equal-looking strings in different forms hash differently, by design. |
| HFS Plus on macOS | Stores names "fully decomposed and in canonical order", by the decomposition rules of Unicode 3.2 from Mac OS X 10.3 on ([Apple TN1150](https://developer.apple.com/library/archive/technotes/tn/tn1150.html)) | Git needs `core.precomposeUnicode` to undo the decomposition "when sharing a repository between Mac OS and Linux or Windows" ([`git-config`](https://git-scm.com/docs/git-config)). |
| Python `unicodedata` | Current tables per release, plus a frozen `ucd_3_2_0` for applications such as IDNA ([Python 3.12 `unicodedata`](https://docs.python.org/3.12/library/unicodedata.html)) | A rule built on the current tables changes with the interpreter. |

PRECIS is the strongest argument for normalizing, and it addresses a different problem.
It is aimed at strings in "protocol slots (such as addresses and identifiers)" compared "for purposes of authentication or authorization" ([RFC 8264](https://www.rfc-editor.org/rfc/rfc8264.txt), section 1), where a person types the string and expects a match.
Our strings are recorded data, and a record hash asks whether the bytes changed, not whether two people meant the same name.
PRECIS itself keeps case where false matches matter: for passwords, RFC 8264 recommends that implementations "preserve the case of all code points contained in such strings and then perform case-sensitive comparison" ([RFC 8264](https://www.rfc-editor.org/rfc/rfc8264.txt), section 5.2.3).
RFC 8265 advises delaying case mapping "to the last possible moment" because it loses information ([RFC 8265](https://www.rfc-editor.org/rfc/rfc8265.txt)).
PRECIS still applies NFC to passwords ("Unicode Normalization Form C (NFC) MUST be applied to all strings", RFC 8265, section 4.2.2), so it is a precedent for preserving case, not for leaving strings without normalization.

Real failures show what is at stake when normalization or case mapping enters an identity check:

- Spotify, 2013.
  Spotify canonicalized usernames with an XMPP `nodeprep` function that it assumed was idempotent (in the post's words, "We were relying on `nodeprep.prepare` being idempotent, and it wasn’t"), so a crafted username could take over another account ([Spotify engineering](https://engineering.atspotify.com/2013/6/creative-usernames)).
  The root cause was a change in Python's own `unicodedata` between Python 2.4 and 2.5, which the post describes as "changes in the standard python library from one python version to the next".
  The Spotify case is the closest precedent for ours: an interpreter upgrade changed a canonical form.
- Django, CVE-2019-19844.
  An email address "that is equal to an existing user's email address after case transformation of Unicode characters" could receive another user's password reset token ([NVD record](https://services.nvd.nist.gov/rest/json/cves/2.0?cveId=CVE-2019-19844)).
  Django's fix sends the reset to the address stored in the database ([Django security release](https://www.djangoproject.com/weblog/2019/dec/18/security-releases/)).
- GitHub, 2019.
  A researcher reported that GitHub's password reset compared a lowercased address and then mailed the address as typed, so the Turkish letter `ı`, which has no dot, could redirect a reset token ([write-up on DEV Community](https://dev.to/jagracey/hacking-github-s-auth-with-unicode-s-turkish-dotless-i-460n)).
  We found no advisory hosted by GitHub, so this report rests on the researcher's own account.

The interpreter dependence of a digest reaches anyone who compares two locks built on different machines, which is the core use of a lock ([ADR 0002](0002-the-lockfile-is-the-product.md)).
A research group that locks a test set on Python 3.12 and a reviewer who checks it on Python 3.15 must get the same snapshot ID.
Data-versioning tools that hash files, such as DVC ([DVC internal files](https://doc.dvc.org/user-guide/project-structure/internal-files)), hash bytes and never meet this problem; provsnap meets it because it hashes parsed records, not files.

## Considered Options

1. No normalization, with valid Unicode required, ASCII identifiers, no Unicode-table calls in the pure core, and the behavior documented (chosen).
2. Normalizing to NFC.
3. Normalizing to NFC and rejecting code points unassigned in the interpreter's Unicode version.
4. No normalization, with no further rules.

## Decision Outcome

We chose option 1.
It is the only option whose digests do not depend on the interpreter's Unicode version, because no step in it reads a Unicode table.
It records what the provider sent and fails on invalid text at the boundary where the text enters.
A guard test can check it mechanically.

### Rules

- Strings are never normalized.
  No NFC, NFD, NFKC, or NFKD form is applied, and a string is hashed with exactly the code points the provider sent.
- Strings must be valid Unicode.
  Invalid UTF-8 and lone surrogates are typed errors at the adapter boundary, and string columns are checked with `validate(full=True)`.
- The one exception is a PubChem annotation page that is not valid UTF-8.
  It keeps its raw bytes, its invalid bytes are decoded by the fixed Windows-1252 rule of [ADR 0035](0035-pubchem-fetch-paths.md), and each record whose text held a byte the rule decoded is flagged as repaired.
  The rule is a fixed table of bytes, so it reads no Unicode table, and known-answer vectors cover it.
- Column names, role names, `_id` values, license IDs, and the recipe's `name` are ASCII, each with a stated grammar.
- `_core/` never calls a function that reads Unicode tables.
  That covers `str.upper`, `str.lower`, `str.casefold`, `str.isspace`, `str.isalpha`, `split` and `strip` without arguments, anything in `unicodedata`, and `re` character classes without `re.ASCII`.
- The documentation states that two strings which look the same in different normalization forms are different values.

### Consequences

- Good: a string hashes the same on every supported interpreter, whatever its Unicode version.
- Good: invalid text never reaches a hash, because it fails with a typed error where it enters, except for repaired PubChem text, which is decoded by a fixed rule and flagged.
- Good: a verifier in another language needs only UTF-8 encoding and SHA-256, not a Unicode library at a matching version.
- Good: the sequence digest follows the same rule and maps letter case byte by byte, on ASCII letters only ([ADR 0022](0022-sequence-digest.md)).
- Bad: two strings that render alike in different normalization forms have different digests.
  A `diff` between a source that sends NFC and one that sends NFD reports a change where a reader sees none.
- Bad: any comparison that a user wants to be insensitive to normalization or case has to be done outside the hash, by the user or by a later feature.
- Risk: a dependency outside `_core/`, or a new helper inside it, could read Unicode tables without anyone noticing.
  The guard test catches a new helper inside `_core/`; the cross-interpreter tests catch either case if their inputs hold characters that differ between Unicode versions.
- Risk: the repair rule could spread to other sources by habit; it is stated for PubChem annotation pages only, and any other source needs a decision record of its own.
- Risk: the `rfc8785` library raises a bare `UnicodeEncodeError` on a lone surrogate in a key, so the `rfc8785` wrapper maps it to a typed error ([ADR 0018](0018-canonical-json-and-number-domain.md)).

### Confirmation

- A guard test walks `_core/` and fails on any banned call, beside the other pure-core guards ([ADR 0008](0008-pure-core-behind-six-ports.md), [ADR 0045](0045-test-guards.md)).
  The guard is `tests/_guards/unicode_tables.py`, run by `tests/unit/test_guard_unicode_tables.py`, and it bans the case methods, the classification methods, argument-less `split` and `strip`, any import of `unicodedata`, and `re` calls without `re.ASCII`.
- The known-answer vectors in `docs/spec/lock-v1-vectors.json` include `str-nfc-e-acute`, `str-nfd-e-acute-not-normalized`, `str-post-unicode-15`, `str-lone-high-surrogate-rejected`, and `str-lone-low-surrogate-rejected` ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
  `pixi run test-all` runs them on Python 3.12, 3.13, 3.14, and 3.15.
- The golden test that runs across interpreters includes strings with characters assigned after Unicode 15.0.
  The `golden-ids` task builds the golden lock on all four interpreters and fails on any difference; its fixtures in `tests/golden/fixtures/` hold non-ASCII text, and none of them holds a character assigned after Unicode 15.0 today.
- `src/provsnap/_core/canonical.py` checks every string and key for a surrogate before its one call into `rfc8785`, so the bare `UnicodeEncodeError` never reaches a caller.
- The repair rule's known-answer vectors, and a contract test that replays a recorded PubChem page with invalid bytes, arrive with the PubChem adapter ([ADR 0035](0035-pubchem-fetch-paths.md)).
- The check with `validate(full=True)` belongs to the adapters, which do not exist yet.
  The adapter contract suite checks it when the first adapter lands.

## Pros and Cons of the Options

### No Normalization, with the Four Rules

Hash the code points the provider sent, require valid Unicode, keep provsnap's own identifiers ASCII, and ban Unicode-table calls in the pure core.

- Good, because no digest depends on the interpreter's Unicode version.
- Good, because it matches RFC 8785, which requires every component to preserve strings "as is" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785.txt), section 3.1).
- Good, because the ban is mechanical and a guard test enforces it.
- Bad, because visually identical strings in different forms are different values, which users must be told.
- Neutral, because it moves normalization, where a user wants it, out of the hash and into analysis.

### Normalizing to NFC

Apply NFC to every string before hashing.

- Good, because strings that differ only in composition hash alike.
- Bad, because its result depends on the interpreter's Unicode version, as the prototypes showed, and UAX #15 guarantees stability only for assigned characters ([UAX #15](https://www.unicode.org/reports/tr15/tr15-58.html), section 3).
- Bad, because the hash then covers a string the provider never sent.
- Bad, because a verifier in another language must reproduce NFC at exactly the right Unicode version.

### Normalizing to NFC and Rejecting Unassigned Code Points

Apply NFC, and reject any string that holds a code point unassigned in the interpreter's Unicode version, as the normalization process for stabilized strings in UAX #15 does (section 12.1) and as IDNA2008 and PRECIS do for unassigned code points ([RFC 5894](https://www.rfc-editor.org/rfc/rfc5894.txt), [RFC 8264](https://www.rfc-editor.org/rfc/rfc8264.txt)).

- Good, because a string that is accepted normalizes the same on every later version.
- Bad, because whether a string is accepted still depends on the interpreter: UAX #15 says the outcome is that "either the same string will result, or an error will occur".
  A record with a character added in Unicode 16.0 would lock on Python 3.14 and fail on Python 3.12.
- Bad, because it rejects valid text that a provider has already published.
- Bad, because it still reads Unicode tables in the pure core.

### No Normalization, with no Further Rules

Hash strings as received, and say nothing about validity, identifiers, or case mapping.

- Good, because it is the smallest rule.
- Bad, because case mapping and whitespace tests elsewhere in the core, such as the design plan's sequence digest, would still let the interpreter's tables reach a digest.
- Bad, because unchecked input would let invalid text reach a hash, and pyarrow's default validation does not catch invalid UTF-8.

## Open Questions and Further Research

- How often do our providers send strings that are not in NFC, or the same text in two forms?
  A survey of Protein Data Bank (PDB) entry titles, PubChem annotation text, and ChEMBL descriptions would tell us how often users will see a change in `diff` that they cannot see on screen.
  It would also tell us whether the documentation needs examples from real data.
  We would find out by scanning one release of each source offline and counting strings that differ from their NFC form (research priority: medium).
- Should provsnap offer an unhashed, normalized convenience column, or a `diff` option that reports changes that vanish under NFC?
  Either would help users without touching a digest, at the cost of putting Unicode tables back into provsnap outside the core, where the output would depend on the interpreter.
  We would decide after the survey above shows whether the problem is common (research priority: low).
- The `rfc8785` library documents that all its APIs raise `CanonicalizationError` on a serialization failure, but our prototype got a bare `UnicodeEncodeError` for a lone surrogate in a key, and the library's latest release is 0.1.4 from 2024 ([the `rfc8785.py` README](https://raw.githubusercontent.com/trailofbits/rfc8785.py/main/README.md)).
  Our pre-check holds even if a later release changes that path, and the known-answer vectors should keep a surrogate in a key as well as in a value.
  We would check the vector file for that case (research priority: low).
- Each of the four releases in the table carries a newer Unicode database than the one before, so Python 3.16 will presumably carry a newer one too; Unicode 18.0.0 is already published ([UAX #15, revision 58](https://www.unicode.org/reports/tr15/tr15-58.html)).
  The cross-interpreter tests should gain a string with a character from the newest Unicode version each time we add an interpreter (research priority: low).

## Related Decisions

- [ADR 0007](0007-supported-platforms-and-python-versions.md): the supported interpreters, whose Unicode versions differ.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the pure core that this rule keeps free of Unicode tables.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the known-answer vectors that pin the string rules.
- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON, whose wrapper maps the bare surrogate error.
- [ADR 0020](0020-record-hash-coverage.md): the record hash that strings enter.
- [ADR 0022](0022-sequence-digest.md): the sequence digest, which maps letter case on ASCII bytes only.
- [ADR 0035](0035-pubchem-fetch-paths.md): the Windows-1252 repair rule for PubChem annotation pages.
- [ADR 0045](0045-test-guards.md): the test guards, among them the banned-call guard.

## References

1. [unicodedata: Unicode Database (Python 3.12)](https://docs.python.org/3.12/library/unicodedata.html).
   Python Software Foundation, Python 3.12.16 documentation.
   Accessed 2026-11-28.
2. [unicodedata: Unicode Database (Python 3.13)](https://docs.python.org/3.13/library/unicodedata.html).
   Python Software Foundation, Python 3.13.18 documentation.
   Accessed 2026-11-28.
3. [unicodedata: Unicode Database (Python 3.14)](https://docs.python.org/3.14/library/unicodedata.html).
   Python Software Foundation, Python 3.14.10 documentation.
   Accessed 2026-11-28.
4. [unicodedata: Unicode Database (Python 3.15)](https://docs.python.org/3.15/library/unicodedata.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
5. [What's New in Python 3.13](https://docs.python.org/3.13/whatsnew/3.13.html), with the pages for [3.14](https://docs.python.org/3.14/whatsnew/3.14.html) and [3.15](https://docs.python.org/3.15/whatsnew/3.15.html).
   Python Software Foundation.
   Accessed 2026-11-28.
6. [Built-in Types: str methods (Python 3.12)](https://docs.python.org/3.12/library/stdtypes.html).
   Python Software Foundation.
   Accessed 2026-11-28.
7. [UAX #15: Unicode Normalization Forms](https://www.unicode.org/reports/tr15/tr15-58.html).
   Unicode Consortium, revision 58, Unicode 18.0.0, 2026-08-12.
   Accessed 2026-11-28.
8. [Unicode Character Encoding Stability Policies](https://www.unicode.org/policies/stability_policy.html).
   Unicode Consortium, updated 2026-05-26.
   Accessed 2026-11-28.
9. [DerivedAge.txt](https://www.unicode.org/Public/16.0.0/ucd/DerivedAge.txt).
   Unicode Character Database 16.0.0, 2024.
   Accessed 2026-11-28.
10. [UnicodeData.txt](https://www.unicode.org/Public/16.0.0/ucd/UnicodeData.txt).
    Unicode Character Database 16.0.0.
    Accessed 2026-11-28.
11. [UnicodeData.txt](https://www.unicode.org/Public/15.1.0/ucd/UnicodeData.txt).
    Unicode Character Database 15.1.0.
    Accessed 2026-11-28.
12. [pyarrow.Array](https://arrow.apache.org/docs/python/generated/pyarrow.Array.html).
    Apache Arrow, version 26.0.1 documentation.
    Accessed 2026-11-28.
13. [Arrow C++ array validation source, `validate.cc`](https://raw.githubusercontent.com/apache/arrow/apache-arrow-26.0.1/cpp/src/arrow/array/validate.cc).
    Apache Arrow, tag apache-arrow-26.0.1.
    Accessed 2026-11-28.
14. [rfc8785.py README](https://raw.githubusercontent.com/trailofbits/rfc8785.py/main/README.md).
    Trail of Bits, release 0.1.4.
    Accessed 2026-11-28.
15. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785.txt).
    A.
    Rundgren, B.
    Jordan, S.
    Erdtman, Informational, June 2020.
    Accessed 2026-11-28.
16. [RFC 8264: PRECIS Framework](https://www.rfc-editor.org/rfc/rfc8264.txt).
    P.
    Saint-Andre, M.
    Blanchet, Proposed Standard, October 2017.
    Accessed 2026-11-28.
17. [RFC 8265: Preparation, Enforcement, and Comparison of Internationalized Strings Representing Usernames and Passwords](https://www.rfc-editor.org/rfc/rfc8265.txt).
    P.
    Saint-Andre, A.
    Melnikov, Proposed Standard, October 2017.
    Accessed 2026-11-28.
18. [RFC 5894: IDNA: Background, Explanation, and Rationale](https://www.rfc-editor.org/rfc/rfc5894.txt).
    J.
    Klensin, Informational, August 2010.
    Accessed 2026-11-28.
19. [UTS #46: Unicode IDNA Compatibility Processing](https://www.unicode.org/reports/tr46/tr46-36.html).
    Unicode Consortium, revision 36, Unicode 18.0.0.
    Accessed 2026-11-28.
20. [Technical Note TN1150: HFS Plus Volume Format](https://developer.apple.com/library/archive/technotes/tn/tn1150.html).
    Apple.
    Accessed 2026-11-28.
21. [git-config: core.precomposeUnicode](https://git-scm.com/docs/git-config).
    Git project, Git 2.56.1.
    Accessed 2026-11-28.
22. [Creative usernames and Spotify account hijacking](https://engineering.atspotify.com/2013/6/creative-usernames).
    Spotify Engineering, 2013-06-18.
    Accessed 2026-11-28.
23. [CVE-2019-19844](https://services.nvd.nist.gov/rest/json/cves/2.0?cveId=CVE-2019-19844).
    National Vulnerability Database, NIST.
    Accessed 2026-11-28.
24. [Django security releases issued: 3.0.1, 2.2.9, and 1.11.27](https://www.djangoproject.com/weblog/2019/dec/18/security-releases/).
    Django Software Foundation, 2019-12-18.
    Accessed 2026-11-28.
25. [Hacking GitHub's Auth with Unicode's Turkish Dotless 'I'](https://dev.to/jagracey/hacking-github-s-auth-with-unicode-s-turkish-dotless-i-460n).
    John Gracey, DEV Community, 2019-12-17.
    Accessed 2026-11-28.
26. [Internal Directories and Files](https://doc.dvc.org/user-guide/project-structure/internal-files).
    DVC User Guide, Iterative.
    Accessed 2026-11-28.
