# ADR 0016: The Normative Specification, Known-Answer Vectors, and a Blind Verifier

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Lock version 1 is defined byte by byte in a normative specification, `docs/spec/lock-v1.md`, which is the authority for every digest.
A language-neutral file of known-answer vectors fixes the expected bytes and digests.
A blind verifier, a second implementation written from the specification alone and never importing provsnap, recomputes every digest, and differential and sensitivity tests compare it with the product.
Two reasons led us here.
First, a snapshot ID is worth citing only if a third party can recompute it without trusting provsnap.
Second, tests written against the product's own output cannot catch a hash that is wrong in the same way every time.
We also draft the specification before the code it governs, and product code may proceed against the draft before we approve it.

## Context and Problem Statement

A snapshot ID is worth citing only if a third party can recompute it without trusting provsnap.
The design plan, our unpublished planning document for provsnap 0.1, stated the hashing rules in six sentences of prose, which two careful engineers could implement differently.
Its test plan had three defenses against a wrong hash: tests that row order does not matter, golden locks, and a check that every platform gives one snapshot ID.
All three pass for a canonicalizer that drops a field, sorts by the wrong key, or hashes hex text where raw bytes were meant.
The code under test writes each golden lock, so the lock repeats that code's mistakes.
Adding mutation testing ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)) would not close that gap: it shows whether the tests notice a change, and it does not show which of two behaviors is the specified one.
No part of that plan would catch a hash that is wrong in the same way every time.
A second implementation, written from a specification, is the standard defense against such an error.

That last claim has a long record outside provsnap.
McKeeman described differential testing in 1998: it "requires that two or more comparable systems be available to the tester", which are given mechanically generated inputs, and "If (we might say when) the results differ", the tester has a candidate bug ([McKeeman 1998](https://web.archive.org/web/20061031200115/http://www.hpl.hp.com/hpjournal/dtj/vol10num1/vol10num1art9.pdf)).
Csmith applied the idea to C compilers on the premise that "if one has multiple, deterministic implementations of the same specification, all implementations must produce the same result from the same valid input".
Its authors "reported more than 325 previously unknown bugs to compiler developers" ([Yang et al., PLDI 2011](https://users.cs.utah.edu/~regehr/papers/pldi11-preprint.pdf)).

The same practice is a condition of maturity in standards bodies.
RFC 2026 let a specification advance to Draft Standard once "at least two independent and interoperable implementations" from different codebases "have been developed" ([RFC 2026](https://www.rfc-editor.org/rfc/rfc2026)).
RFC 6410 keeps "at least two independent" implementations, which must interoperate, as a criterion for an Internet Standard ([RFC 6410](https://www.rfc-editor.org/rfc/rfc6410)).
The W3C Process asks the same, whether there are "implementations created by people other than the authors of the specification" ([W3C Process Document](https://www.w3.org/policies/process/)).

Independence has a known limit.
In one experiment, Knight and Leveson had 27 versions of one program written independently from one specification, at two universities, and rejected, at 99% confidence, the hypothesis that independently developed programs fail independently.
About half of the faults they found involved two or more versions ([Knight and Leveson 1986](https://web.archive.org/web/20201024202555/http://sunnyday.mit.edu/papers/nver-tse.pdf)).
Two implementations written from one specification can share a misreading of it.
Guarding against such a shared misreading takes a second, separate check: values fixed in advance, computed by tools other than the two implementations.

## Decision Drivers

- A third party can recompute every digest in a lock without provsnap's code.
- A hash that is wrong in the same way every time is caught.
- The expected values do not come from the code under test.
- The rules are stated precisely enough that two implementers cannot read them two ways.
- The checks run in the local gate, on every change.
- The cost stays in proportion to a 0.1 release.

## Prior Art and Market

Specifications whose outputs must match byte for byte usually ship known-answer vectors, and the stronger ones add independent implementations or a shared conformance suite.

| Specification or project | What it provides | Form |
| --- | --- | --- |
| RFC 8785, JSON Canonicalization Scheme | A table of number serialization samples (Appendix B), sorting test data, and a list of open-source implementations "verified to be compatible" ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)) | Vectors in the text; implementations listed |
| RFC 8032, EdDSA | A section of test vectors for Ed25519 and Ed448, in hex ([RFC 8032](https://www.rfc-editor.org/rfc/rfc8032)) | Vectors in the text |
| NIST CAVP (Cryptographic Algorithm Validation Program) | Validation testing of approved algorithms, in which the program "will generate test vectors to match the capabilities of a given implementation under test" ([NIST CAVP page](https://csrc.nist.gov/projects/cryptographic-algorithm-validation-program)) | Vectors generated per implementation |
| Project Wycheproof | Test vectors "to test against known attacks, specification inconsistencies, and other various implementation bugs", as JSON with JSON Schema files ([Wycheproof](https://github.com/C2SP/wycheproof)) | Language-neutral JSON, including inputs to reject |
| JSON Schema Test Suite | JSON test cases that are "meant to be language agnostic and should require only a JSON parser" ([JSON Schema Test Suite](https://github.com/json-schema-org/JSON-Schema-Test-Suite)) | Language-neutral JSON |
| CommonMark | A specification whose examples "are intended to double as conformance tests" ([CommonMark Spec](https://spec.commonmark.org/0.31.2/)) | Examples in the text |
| toml-test | "A language-agnostic test suite" of valid and invalid TOML ([toml-test](https://github.com/toml-lang/toml-test)) | Language-neutral files, including inputs to reject |
| sigstore-conformance | "A conformance testing suite for Sigstore clients", with results for known clients "published daily" ([sigstore-conformance](https://github.com/sigstore/sigstore-conformance)) | A test harness run against each client |
| Provsnap lock version 1 | A normative specification, a vector file with accepted and rejected vectors, an independent verifier, and differential tests | Language-neutral JSON, plus a second implementation |

Our approach follows the Wycheproof and toml-test pattern: one language-neutral JSON file, with inputs that must be rejected as well as inputs with expected bytes and digests.
It adds what a vector file alone does not give: a second implementation, built from the text alone, that runs in our own gate.

Outside that group, the data-versioning tools that researchers use today, such as DVC and DataLad, record content hashes of files.
DVC lists each output in `dvc.lock` "including a content hash field (`md5`, `etag`, or `checksum`)" ([DVC documentation](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files)).
In DataLad, git-annex names a file by a key, where "Most key types contain a checksum" ([DataLad Handbook](https://handbook.datalad.org/en/latest/basics/101-115-symlinks.html)).
Our comparison of the field found none that publishes a byte-level specification of its identifiers with vectors for an independent verifier.
A specification of that kind is part of the product for provsnap, whose product is the lock ([ADR 0002](0002-the-lockfile-is-the-product.md)): a check that only provsnap's code can perform is worth little to a journal, a reviewer, or a company's auditor.

## Considered Options

1. A normative specification, known-answer vectors, and a blind verifier, with differential and sensitivity tests, the specification drafted first (chosen).
2. The plan's tests plus mutation testing.
3. A formal model of the hashing scheme.
4. No product code until the specification is approved.

## Decision Outcome

Chosen option: a normative specification, known-answer vectors, and a blind verifier.
It is the only option that catches a consistently wrong hash at a cost in proportion to 0.1, and it gives a third party what they need to check a lock without our code.

### Rules

- **A normative specification:** `docs/spec/lock-v1.md` defines lock version 1 byte by byte: canonical JSON, the record hash, the schema hash, the data root, the license root, the artifact digests, the snapshot ID, and the licensing ID.
  It is the authority for every digest, and it replaces the hashing rules of the design plan.
- **Known-answer vectors:** `docs/spec/lock-v1-vectors.json` is a language-neutral file.
  Each vector gives an input, its exact canonical bytes, and its digest, and some vectors are inputs that must be rejected.
  We compute the digests outside Python, with standard tools such as `sha256sum`.
  We check a selection of the vectors by hand, with shell tools.
- **A blind verifier:** A second implementation in `tests/oracle/` uses only the standard library and never imports provsnap.
  It is written from the specification alone, by someone who has not read `src/provsnap/`.
  It recomputes every digest from a lockfile and the records as JSON Lines.
- **Differential and sensitivity tests:** A Hypothesis test compares the verifier with the product on generated inputs.
  Sensitivity tests check that changing any value in `content` changes the snapshot ID and that changing any value in `context` does not.
  They also check that changing a hashed field changes the data root, and that changing a license changes only the license root.
- **Specification first:** We draft the specification before the code it governs.
  Product code may be written against the draft before we approve it.
  The draft lists every choice it makes that our earlier design records do not settle, and we approve those choices together with the text.
  The code and the vectors follow any change that approval makes to the draft.
- **Licenses:** The vector file is data, so it is licensed `CC0-1.0` ([ADR 0006](0006-data-is-never-apache-licensed.md)).
  The lock's JSON Schema, `docs/spec/lock-v1.schema.json`, is generated from the code and is a specification artifact, so it stays Apache-2.0 like the specification text.

Hypothesis, the library the differential test uses, is "the property-based testing library for Python", which generates inputs "in whatever range you describe" ([Hypothesis](https://hypothesis.readthedocs.io/en/latest/)).

We have not yet approved the specification: the draft and its list of added decisions await our review, and until then the rules it adds are proposals, apart from those we have already ruled on one by one.

### Consequences

- Good: the vector and verifier tests run in the local gate ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), so a change that alters any digest fails there.
- Good: a third party can check a lock with the specification and the vectors alone, without any code from provsnap.
  So far this rests on our own verifiers.
  Twice, an implementer given only a draft of the specification and its vectors wrote a verifier that reproduced every vector of that draft; no one outside the project has yet done so.
- Good: Appendix B of the specification lists the hand-checked selection.
  The 24 vectors it then listed were recomputed on 2026-11-28 in clean `bash` and `zsh` sessions, and all 24 digests matched; the current draft lists 23.
- Good: the mutation report shows which mutants only the verifier tests kill.
- Neutral: nothing is released before 0.1, so a change that approval makes to the draft breaks no published lock.
- Neutral: after release, a change to a rule that decides a digest needs a new lock version ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- Bad: two implementations and a vector file must change together, which costs time on every change to the format.
- Risk: the product and the verifier are both written from the same text, so a sentence that both implementers misread the same way would pass the differential test.
  Such a sentence would be a case of the correlated failures that Knight and Leveson measured in one experiment ([Knight and Leveson 1986](https://web.archive.org/web/20201024202555/http://sunnyday.mit.edu/papers/nver-tse.pdf)).
  The vectors reduce this risk where their expected values are checked against published values, such as the number samples of RFC 8785 Appendix B ([RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)).
  For the other vectors, `sha256sum` confirms only the final hash of the stated bytes, so only a reader of the text would find a misreading of a rule that has no outside reference.
  That is why the hand check and the approval matter.
- Risk: the verifier is blind only while its author has not read `src/provsnap/`.
  A test enforces the rule that the verifier never imports provsnap; the rule that its author has not read the product can be kept only by how we assign the work, and we would notice a breach only in review.

### Confirmation

- `docs/spec/lock-v1.md` and `docs/spec/lock-v1-vectors.json` are in the repository; `tests/unit/test_spec_document.py` checks that every vector the specification cites exists, that every vector is cited, and that each is cited under its own section.
- `tests/oracle/test_vectors.py` runs the vectors through the independent verifier, and `tests/oracle/test_verifier.py` runs the verifier on example locks, including a changed record and a changed license.
- `tests/property/test_oracle_*.py` are the differential tests between the verifier and the product.
- `tests/property/test_core_lock.py` holds sensitivity tests: any order of a recipe gives one snapshot ID, any `context` leaves both IDs unchanged, and a change to one leaf of `content` changes the snapshot ID.
- `REUSE.toml` declares `CC0-1.0` for `docs/spec/lock-v1-vectors.json`, and the REUSE check in the gate reads it ([ADR 0047](0047-reuse-and-spdx-headers.md)).
- The layering guard in `tests/_guards/layering.py` fails if anything in `tests/oracle/` imports provsnap ([ADR 0045](0045-test-guards.md)).
- The approval of the specification is the remaining confirmation; it is a review, not a test.

## Pros and Cons of the Options

### A Normative Specification, Known-Answer Vectors, and a Blind Verifier

A byte-level specification, a vector file computed outside Python, a second implementation from the text alone, and differential and sensitivity tests.

- Good, because the expected values do not come from the code under test, so a consistently wrong hash fails.
- Good, because the verifier is evidence that the text alone is enough to implement the format, which is what a third party needs.
  Its author worked from the specification without reading the product, though the success of one implementer does not prove that every reader would succeed.
- Good, because the vector file is language-neutral, as Wycheproof's and toml-test's are, so an implementer in another language can use it directly.
- Bad, because every change to the format touches three artifacts.
- Bad, because the two implementations share one source text, so their independence is partial.

### The Plan's Tests plus Mutation Testing

Order-invariance tests, golden locks, cross-platform equality, and mutation testing.

- Good, because it is cheap and already planned.
- Bad, because these tests catch a change in behavior, not a behavior that was wrong from the start.
  A golden lock repeats the mistakes of the code that wrote it, and mutation testing cannot say which of two behaviors is the specified one.

### A Formal Model of the Hashing Scheme

A machine-checked model of the canonical form, the hashes, and the trees.

- Good, because it could prove properties, such as that `context` never reaches the snapshot ID, for all inputs.
- Bad, because it is out of proportion for 0.1, and a model is itself a second statement of the rules that must be kept in step with the text.

### No Product Code Until the Specification Is Approved

Write and approve the specification first, then write the product.

- Good, because the code would follow a settled text, with no rework after approval.
- Bad, because writing the product against the draft is how many of the draft's gaps are found: differential tests between the product and the verifier showed rules that the draft had left open.
- That option was our first rule.
  We relaxed it, so code may proceed against the draft and then follow any change that approval makes.

## Open Questions and Further Research

- Can an implementer outside the project, in another language, reproduce every vector from the specification alone?
  An outside implementation would be the strongest test of the text and the closest match to the independent implementations that RFC 2026 asks for ([RFC 2026](https://www.rfc-editor.org/rfc/rfc2026)).
  We would find out by commissioning or inviting an implementation in Go, Rust, or JavaScript and recording every question its author has to ask.
  (research priority: high)
- How independent are our product and our verifier in practice?
  We could classify every disagreement found so far by cause, following Knight and Leveson ([Knight and Leveson 1986](https://web.archive.org/web/20201024202555/http://sunnyday.mit.edu/papers/nver-tse.pdf)), and count how many defects both implementations shared, to see how much the vectors and the hand check add.
  (research priority: medium)
- Should the vectors be published as a conformance suite with a harness, as sigstore-conformance and toml-test are ([sigstore-conformance](https://github.com/sigstore/sigstore-conformance); [toml-test](https://github.com/toml-lang/toml-test)), so that any verifier can report a pass or a failure in one command?
  (research priority: medium)
- Is a formal model worth its cost for a later lock version, for the properties that matter most to a citation, such as that `context` never reaches an ID?
  (research priority: low)
- How is a change to the specification versioned after 0.1, so that the text, the vectors, and both implementations move together ([ADR 0028](0028-lock-versioning-and-strict-reading.md))?
  (research priority: low)

## Related Decisions

- [ADR 0017](0017-lock-in-three-parts.md): the three parts of the lock that the specification defines.
- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON, the first encoding the specification defines.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): mutation testing, whose report shows what only the verifier tests catch.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gate in which the vector and verifier tests run.
- [ADR 0006](0006-data-is-never-apache-licensed.md): why the vector file is `CC0-1.0`.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): why a digest rule changes only with a new lock version after release.
- [ADR 0002](0002-the-lockfile-is-the-product.md): the lockfile is the product, and anyone can check it.

## References

1. [Differential Testing for Software](https://web.archive.org/web/20061031200115/http://www.hpl.hp.com/hpjournal/dtj/vol10num1/vol10num1art9.pdf).
   William M.
   McKeeman, Digital Technical Journal 10(1), 1998 (archived copy).
   Accessed 2026-11-28.
2. [Finding and Understanding Bugs in C Compilers](https://users.cs.utah.edu/~regehr/papers/pldi11-preprint.pdf).
   Xuejun Yang, Yang Chen, Eric Eide, John Regehr, PLDI 2011 (author preprint).
   Accessed 2026-11-28.
3. [An Experimental Evaluation of the Assumption of Independence in Multi-Version Programming](https://web.archive.org/web/20201024202555/http://sunnyday.mit.edu/papers/nver-tse.pdf).
   John C.
   Knight and Nancy G.
   Leveson, IEEE Transactions on Software Engineering, January 1986 (archived copy).
   Accessed 2026-11-28.
4. [RFC 2026: The Internet Standards Process, Revision 3](https://www.rfc-editor.org/rfc/rfc2026).
   S.
   Bradner, IETF, October 1996.
   Accessed 2026-11-28.
5. [RFC 6410: Reducing the Standards Track to Two Maturity Levels](https://www.rfc-editor.org/rfc/rfc6410).
   R.
   Housley, D.
   Crocker, E.
   Burger, IETF, October 2011.
   Accessed 2026-11-28.
6. [W3C Process Document](https://www.w3.org/policies/process/).
   World Wide Web Consortium, 18 August 2025.
   Accessed 2026-11-28.
7. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785).
   A.
   Rundgren, B.
   Jordan, S.
   Erdtman, June 2020.
   Accessed 2026-11-28.
8. [RFC 8032: Edwards-Curve Digital Signature Algorithm (EdDSA)](https://www.rfc-editor.org/rfc/rfc8032).
   S.
   Josefsson, I.
   Liusvaara, IRTF, January 2017.
   Accessed 2026-11-28.
9. [Cryptographic Algorithm Validation Program](https://csrc.nist.gov/projects/cryptographic-algorithm-validation-program).
   NIST Computer Security Resource Center.
   Accessed 2026-11-28.
10. [Project Wycheproof](https://github.com/C2SP/wycheproof).
    C2SP.
    Accessed 2026-11-28.
11. [JSON Schema Test Suite](https://github.com/json-schema-org/JSON-Schema-Test-Suite).
    JSON Schema organization.
    Accessed 2026-11-28.
12. [CommonMark Spec, version 0.31.2](https://spec.commonmark.org/0.31.2/).
    John MacFarlane, 2024-01-28.
    Accessed 2026-11-28.
13. [toml-test](https://github.com/toml-lang/toml-test).
    toml-lang.
    Accessed 2026-11-28.
14. [sigstore-conformance](https://github.com/sigstore/sigstore-conformance).
    Sigstore project.
    Accessed 2026-11-28.
15. [Hypothesis](https://hypothesis.readthedocs.io/en/latest/).
    Hypothesis developers.
    Accessed 2026-11-28.
16. [dvc.yaml](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files).
    DVC documentation.
    Accessed 2026-11-28.
17. [Data integrity](https://handbook.datalad.org/en/latest/basics/101-115-symlinks.html).
    The DataLad Handbook, section 3.2.
    Accessed 2026-11-28.
