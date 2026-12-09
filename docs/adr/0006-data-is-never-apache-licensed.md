# ADR 0006: Data Files Are Never Licensed Apache-2.0

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

No data file in the provsnap repository is licensed Apache-2.0: every test fixture, golden input, and known-answer vector is `CC0-1.0` or `LicenseRef-public-domain`.
Code, documentation, the specification text, and the lock's JSON Schema, which is generated from the code, stay Apache-2.0.
We chose this because, in our reading of the Creative Commons and research-data guidance below, a software license is the wrong instrument for data.
Data needs a dedication or license that covers data, and CC0 waives database rights as well as copyright, so anyone can reuse our fixtures and vectors without conditions.

## Context and Problem Statement

Our code, documentation, and specification text are licensed Apache-2.0 ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).
The repository also holds data: test fixtures, golden inputs, and the known-answer vectors of the lock specification, `docs/spec/lock-v1-vectors.json`.
Under REUSE, every file, data included, states its license, in a header or in an entry of `REUSE.toml` ([ADR 0047](0047-reuse-and-spdx-headers.md)).
The REUSE specification allows licensing information to be "associated with a file through a `REUSE.toml` file" and requires each license text in `LICENSES/` ([REUSE Specification 3.3](https://reuse.software/spec-3.3/)).

Our rule for fixtures under REUSE accepted three licenses before this record: `CC0-1.0`, `LicenseRef-public-domain`, and Apache-2.0.
The vectors file was licensed Apache-2.0, like the specification text.
The lock's JSON Schema, `docs/spec/lock-v1.schema.json`, sits beside it in `docs/spec/` and is generated from the lock models in the code.

These files raise a licensing question: software licenses and data licenses are written for different things.
Creative Commons recommends "against using Creative Commons licenses for software", because "CC licenses do not contain specific terms about the distribution of source code" and "Many software licenses also address patent rights".
The same FAQ says that "CC licenses can be used on databases" ([Creative Commons FAQ](https://creativecommons.org/faq/)).
Guidance from research-data services makes the converse point: the DCC, a UK service for research data, notes that CC0's "rights waived include database rights, so CC0 is suitable for use with data" ([DCC, How to License Research Data](https://www.dcc.ac.uk/guidance/how-guides/license-research-data)).
The Turing Way notes that the Open Data Commons licenses "were made specifically to be applied to data" ([The Turing Way, Data Licenses](https://book.the-turing-way.org/reproducible-research/licensing/licensing-data)).
Eindhoven University of Technology's handbook says that "Creative Commons licenses and Open Database licenses are suitable for data but not for software" ([TU/e, Data & Software Licensing](https://rdm.tue.nl/docs/after-research/licensing/)).
We found no source that says in those words that Apache-2.0 fits data poorly; the case rests on these statements and on what Apache-2.0 lacks, such as any term for database rights.

The REUSE FAQ raises a second question, what can be licensed at all: it notes that "data files and configuration files may not meet that threshold" of originality.
It suggests "Waive your copyright using the CC0-1.0 license or another similar public domain dedication", and says that "you can only apply licenses to your own works" ([REUSE frequently asked questions](https://reuse.software/faq/)).
A fixture recorded from a provider is the provider's data under the provider's terms, not ours to relicense.

Data that provsnap fetches from providers is a separate matter: its terms are the providers' own, and [ADR 0030](0030-license-engine.md) covers how provsnap reports them.

## Decision Drivers

- Every file in the repository carries a license suited to what it is.
- Anyone can reuse our fixtures and known-answer vectors, for example to build an independent verifier, without conditions.
- We never claim to license data that is not ours, or rights that may not exist.
- A machine check can enforce the rule for fixtures.
- Files generated from the code keep the code's license.

## Prior Art and Market

| License | Written for | Effect | Notes |
| --- | --- | --- | --- |
| CC0 1.0 | Any work, including data | Waiver, with a fallback license | Waives database rights, and waives no trademark or patent rights of the person who applies it ([CC0 legal code](https://creativecommons.org/publicdomain/zero/1.0/legalcode.en); [CC0 deed](https://creativecommons.org/publicdomain/zero/1.0/)) |
| CC BY 4.0 | Any work, including data | Attribution | Version 4 licenses explicitly include database rights ([CC BY 4.0 deed](https://creativecommons.org/licenses/by/4.0/); [DCC guidance](https://www.dcc.ac.uk/guidance/how-guides/license-research-data)) |
| CC BY-SA 3.0 | Any work | Attribution and share-alike | Version 3 licenses do not explicitly cover database rights ([DCC guidance](https://www.dcc.ac.uk/guidance/how-guides/license-research-data)) |
| Open Data Commons (ODC) Public Domain Dedication and License (PDDL) 1.0 | Data and databases | Public domain dedication | "places the data(base) in the public domain (waiving all rights)" ([Open Data Commons PDDL](https://opendatacommons.org/licenses/pddl/)) |
| ODC-By 1.0 | Data and databases | Attribution | "Attribution for Data/Databases" ([ODC-By](https://opendatacommons.org/licenses/by/)) |
| ODbL 1.0 | Data and databases | Attribution and share-alike | "Attribution and Share-Alike for Data/Databases" ([ODbL](https://opendatacommons.org/licenses/odbl/)) |
| Apache-2.0 | Software | Copyright and patent license, `NOTICE` | Written for software, with patent and attribution terms ([Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)) |

The providers whose data provsnap pins show the same range of licenses.
The RCSB Protein Data Bank (RCSB PDB) makes its archive files and API data "available under the CC0 1.0 Universal (CC0 1.0) Public Domain Dedication" ([RCSB PDB usage policy](https://www.rcsb.org/pages/usage-policy)).
ChEMBL "is made available on a Creative Commons Attribution-Share Alike 3.0 Unported License" ([ChEMBL interface documentation](https://chembl.gitbook.io/chembl-interface-documentation/about); [ChEMBL release README](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README)).
The National Center for Biotechnology Information (NCBI), which runs PubChem, states that "Information that is created by or for the US government on this site is within the public domain".
It also "places no restrictions on the use or distribution of the data", while some of those who submit data "may claim patent, copyright, or other intellectual property rights" ([NCBI policies and disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/)).
UniProt applies CC BY 4.0 to the parts of its databases that copyright covers ([UniProt LICENSE](https://ftp.uniprot.org/pub/databases/uniprot/LICENSE)).
None of them uses a software license for data.

Other projects mix licenses in one repository.
NumPy's wheel, for example, declares `BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0` ([NumPy package metadata](https://pypi.org/pypi/numpy/json)), and the `reuse` tool's own distribution declares `Apache-2.0 AND CC0-1.0 AND CC-BY-SA-4.0 AND GPL-3.0-or-later` ([reuse, PyPI JSON metadata](https://pypi.org/pypi/reuse/json)).
GitHub's Choose a License offers a counterpoint to splitting licenses by kind.
It says that "Open source software licenses can be also used for non-software works and are often the best choice, especially when the works in question can be edited and versioned as source" ([Choose a License, Non-Software Licenses](https://choosealicense.com/non-software/)).
That counterpoint supports keeping our documentation, specification text, and generated schema under Apache-2.0; it does not speak to data.

Both identifiers that the rule allows are valid in SPDX (Software Package Data Exchange): `CC0-1.0` is a listed identifier ([SPDX License List](https://spdx.org/licenses/)).
`LicenseRef-public-domain` follows the `LicenseRef-` form that SPDX defines for licenses outside the list ([SPDX 3.0.1, Annex B](https://spdx.github.io/spdx-spec/v3.0.1/annexes/spdx-license-expressions/)), a form that REUSE also accepts ([REUSE Specification 3.3](https://reuse.software/spec-3.3/)).

A group that writes its own verifier of provsnap locks can copy the known-answer vectors into its own test suite, whatever its license, with no notice to carry.

## Considered Options

1. Data files under `CC0-1.0` or `LicenseRef-public-domain` only; code, documentation, specification text, and the generated JSON Schema under Apache-2.0 (chosen).
2. Apache-2.0 for data as well as code, as the fixture rule and the vectors file first had it.
3. Treating the JSON Schema as data.
4. An Open Data Commons dedication, such as the PDDL, for data.

## Decision Outcome

We chose option 1.
It gives data a dedication that covers data and waives database rights as well as copyright, keeps one license for everything generated from or written as code, and can be checked by a guard.

### Rules

- No data file in the repository is licensed Apache-2.0.
- A data file is licensed `CC0-1.0` or `LicenseRef-public-domain`.
  This covers every test fixture, golden input, and known-answer vector.
- `LICENSES/CC0-1.0.txt` is committed.
- `docs/spec/lock-v1-vectors.json` is licensed `CC0-1.0`.
- Code, documentation, and the specification text stay Apache-2.0.
- The JSON Schema `docs/spec/lock-v1.schema.json` stays Apache-2.0.
  It is a specification artifact generated from the code, licensed like the specification text, and it is not data.
- Every file under `tests/` that is not source code carries `CC0-1.0` or `LicenseRef-public-domain`.
  The fixture-license guard fails on any other license, Apache-2.0 included ([ADR 0045](0045-test-guards.md)).

### Consequences

- Neutral: no fixture carried Apache-2.0 when this was decided, so no fixture changed.
  The vectors file changed from Apache-2.0 to `CC0-1.0`.
- Good: the repository's own files carry Apache-2.0 when they are code, documentation, or specification text, and `CC0-1.0` or public-domain terms when they are data.
- Good: a file generated from the code, such as the JSON Schema, is licensed as a specification artifact, not as data.
- Bad: the guard reads only `tests/`, so it does not check the license of a data file elsewhere, such as the vectors file.
- Bad: fixtures recorded from a provider whose terms are not CC0 or public domain, such as ChEMBL under CC BY-SA 3.0, cannot be committed; realistic test data for such sources must be synthesized.
- Risk: a contributor could add a data file outside `tests/` under the Apache-2.0 annotation, for example by widening a pattern in `REUSE.toml`.
  `reuse lint` would pass it, because the file has a license; review is the only check today.

### Confirmation

- `tests/_guards/fixture_licenses.py` allows only `CC0-1.0` and `LicenseRef-public-domain` for every file under `tests/` that is neither Python source nor a `README.md`, and `tests/unit/test_guard_fixture_licenses.py` tests the guard.
- `REUSE.toml` annotates `docs/spec/lock-v1-vectors.json` and the golden fixtures as `CC0-1.0`, and `docs/spec/lock-v1.schema.json` as Apache-2.0; `LICENSES/` holds `Apache-2.0.txt` and `CC0-1.0.txt`.
- `reuse lint` runs in `pixi run check` and fails if a referenced license text is missing.
- No check covers data files outside `tests/`; extending the guard to every data file in the repository is an open question below.

## Pros and Cons of the Options

### CC0 or Public Domain for Data, Apache-2.0 for Code and Generated Artifacts

- Good, because CC0 waives database rights as well as copyright, so reuse needs no conditions.
- Good, because it matches the guidance of Creative Commons and research-data services, and the practice of providers such as the RCSB PDB.
- Good, because a machine can check the fixture rule.
- Bad, because a repository with two licenses needs clear annotations, and a pattern in `REUSE.toml` can reach the wrong files.

### Apache-2.0 for Data as Well as Code

- Good, because one license would cover the whole repository.
- Bad, because a software license carries patent and `NOTICE` terms that mean little for data, and no term for database rights.
- Bad, because it would attach conditions, such as carrying the license and notices, to anyone who copies a vector into their own tests.
- Bad, because it may claim rights in data that has none, or in fixtures that are not ours.

### Treating the JSON Schema as Data

- Good, because a schema looks like data: it is a JSON file.
- Bad, because it is generated from the code and belongs with the specification text, so it keeps that license; licensing it differently from the models it is generated from would split one artifact across two licenses.

### An Open Data Commons Dedication for Data

This option uses the PDDL instead of CC0.

- Good, because it "is worded specifically in database terms" ([DCC guidance](https://www.dcc.ac.uk/guidance/how-guides/license-research-data)).
- Bad, because it gives our files nothing CC0 lacks: both waive database rights, and CC0 is already the license of the RCSB PDB's data and the dedication the REUSE FAQ names.
- Neutral, because the decision also allows `LicenseRef-public-domain`, whose exact scope is an open question below.

## Open Questions and Further Research

- Whether the fixture-license guard should cover every data file in the repository, not only `tests/`, so that a file such as the vectors file is checked as well.
  It matters because the rule applies to all data, while the guard checks one directory.
  We would find out by listing every non-code file outside `tests/` and checking how many a broader guard would need to classify.
  (research priority: medium)
- What exactly `LicenseRef-public-domain` covers, and whether a custom license text for it should be committed in `LICENSES/`, as REUSE expects for each `LicenseRef-` it sees. .
  (research priority: medium)

- Whether US government works used as fixtures, such as NCBI records, are public domain everywhere, or only in the United States.
  It matters now: the planned PubChem contract tests need recorded PubChem responses as fixtures, and under this rule they may be committed only if they can carry `CC0-1.0` or `LicenseRef-public-domain`.
  The answer depends on the label of PubChem's own data, which is still open ([ADR 0003](0003-provsnap-hosts-nothing.md); [ADR 0004](0004-scope-of-0-1.md)).
  A legal opinion on whether US public-domain status holds outside the United States would inform it.
  (research priority: high)
- Whether users who build their own verifiers want the known-answer vectors published separately, for example as a citable deposit.
  (research priority: low)

## Related Decisions

- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): code is Apache-2.0.
- [ADR 0047](0047-reuse-and-spdx-headers.md): REUSE and SPDX headers, and `REUSE.toml`.
- [ADR 0045](0045-test-guards.md): the test suite's guards, including the fixture-license guard.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the specification and its known-answer vectors.
- [ADR 0030](0030-license-engine.md): how provsnap reports the licenses of fetched data.
- [ADR 0004](0004-scope-of-0-1.md): the open label of PubChem's own data, which decides what PubChem fixtures may carry.

## References

1. [REUSE Specification: Version 3.3](https://reuse.software/spec-3.3/).
   Free Software Foundation Europe, 2024-11-14.
   Accessed 2026-11-28.
2. [Frequently Asked Questions](https://creativecommons.org/faq/).
   Creative Commons, last updated 2025-05-13.
   Accessed 2026-11-28.
3. [How to License Research Data](https://www.dcc.ac.uk/guidance/how-guides/license-research-data).
   Alex Ball, Digital Curation Centre, 2011-02-09, revised 2014-07-17.
   Accessed 2026-11-28.
4. [Data Licenses](https://book.the-turing-way.org/reproducible-research/licensing/licensing-data).
   The Turing Way Community, undated.
   Accessed 2026-11-28.
5. [Data & Software Licensing](https://rdm.tue.nl/docs/after-research/licensing/).
   Eindhoven University of Technology, Research Data Management Handbook, updated 2026-11-26.
   Accessed 2026-11-28.
6. [Frequently Asked Questions](https://reuse.software/faq/).
   REUSE, Free Software Foundation Europe, undated.
   Accessed 2026-11-28.
7. [CC0 1.0 Universal, legal code](https://creativecommons.org/publicdomain/zero/1.0/legalcode.en).
   Creative Commons.
   Accessed 2026-11-28.
8. [CC0 1.0 Universal, deed](https://creativecommons.org/publicdomain/zero/1.0/).
   Creative Commons.
   Accessed 2026-11-28.
9. [Attribution 4.0 International, deed](https://creativecommons.org/licenses/by/4.0/).
   Creative Commons.
   Accessed 2026-11-28.
10. [Open Data Commons Public Domain Dedication and License (PDDL)](https://opendatacommons.org/licenses/pddl/).
    Open Data Commons, version 1.0.
    Accessed 2026-11-28.
11. [Open Data Commons Attribution License (ODC-By)](https://opendatacommons.org/licenses/by/).
    Open Data Commons, version 1.0.
    Accessed 2026-11-28.
12. [Open Data Commons Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/).
    Open Data Commons, version 1.0.
    Accessed 2026-11-28.
13. [Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0).
    The Apache Software Foundation, January 2004.
    Accessed 2026-11-28.
14. [RCSB PDB: Usage Policies](https://www.rcsb.org/pages/usage-policy).
    RCSB Protein Data Bank, undated.
    Accessed 2026-11-28.
15. [About (ChEMBL Interface Documentation)](https://chembl.gitbook.io/chembl-interface-documentation/about).
    EMBL-EBI, undated.
    Accessed 2026-11-28.
16. [ChEMBL FTP Directory, `latest/README`](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/README).
    EMBL-EBI, release chembl_37.
    Accessed 2026-11-28.
17. [Policies and Disclaimers](https://www.ncbi.nlm.nih.gov/home/about/policies/).
    National Center for Biotechnology Information, undated.
    Accessed 2026-11-28.
18. [UniProt LICENSE](https://ftp.uniprot.org/pub/databases/uniprot/LICENSE).
    UniProt Consortium, undated.
    Accessed 2026-11-28.
19. [numpy, PyPI JSON metadata](https://pypi.org/pypi/numpy/json).
    PyPI, version 2.5.5.
    Accessed 2026-11-28.
20. [reuse, PyPI JSON metadata](https://pypi.org/pypi/reuse/json).
    PyPI, version 6.3.0.
    Accessed 2026-11-28.
21. [Non-Software Licenses](https://choosealicense.com/non-software/).
    GitHub, Choose a License, undated.
    Accessed 2026-11-28.
22. [SPDX License List](https://spdx.org/licenses/).
    SPDX, version 3.29.0, 2026-09-16.
    Accessed 2026-11-28.
23. [SPDX Specification 3.0.1, Annex B: SPDX license expressions](https://spdx.github.io/spdx-spec/v3.0.1/annexes/spdx-license-expressions/).
    SPDX project, Linux Foundation, version 3.0.1.
    Accessed 2026-11-28.
