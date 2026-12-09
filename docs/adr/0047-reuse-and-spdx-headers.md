# ADR 0047: REUSE and SPDX Headers

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

The repository follows the REUSE specification, and `reuse lint` checks it in the local gate.
Every Python file starts with two SPDX (Software Package Data Exchange) lines, a copyright notice for Scienting and the `Apache-2.0` identifier.
Every other file we write, except the changelog, is covered by an entry in `REUSE.toml`, by name or by a pattern that names one kind of file.
Committed test fixtures follow a separate rule: they are synthetic or come from sources under CC0 or public-domain terms, and never carry Apache-2.0.
We chose this split so that every file's terms are machine-readable, while configuration and documentation files hold only their content, and so that no third-party test fixture can take our license by accident.

## Context and Problem Statement

Provsnap is licensed under Apache-2.0, and its repository is meant to be public.
Every file's copyright holder and license should be stated in a form that tools can read.
The [SPDX specification](https://spdx.github.io/spdx-spec/v2.3.1/using-SPDX-short-identifiers-in-source-files/) gives that form: an `SPDX-License-Identifier` tag that "should appear on its own line in the source file, generally as part of a comment", and an [`SPDX-FileCopyrightText` file tag](https://spdx.github.io/spdx-spec/v2.3.1/file-tags/) for the copyright notice.

The [REUSE Specification 3.3](https://reuse.software/spec-3.3/) builds a repository-wide rule on those tags: "Each Covered File MUST have Licensing Information associated with it."
It allows three ways to associate that information with a file: a comment header, "the RECOMMENDED method"; an adjacent `.license` file; or a `REUSE.toml` file at the root, whose `[[annotations]]` tables name files by path or by glob pattern.
The older central file, `.reuse/dep5`, is [deprecated since REUSE 3.2](https://reuse.software/faq/) and still deprecated in 3.3, which says "you SHOULD create a `REUSE.toml` file instead".

The question is where each file's statement lives: in the file, or in one central file.
A header travels with the file when the file is copied elsewhere; a central entry keeps the file's content clean and stays behind when the file leaves.

Of all the files, test fixtures carry the most risk.
Real provider data comes with the provider's terms, and those terms vary from source to source, even within one record.
The [PubChem PUG-View record for aspirin (CID 2244)](https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/2244/JSON), retrieved on 2026-11-28, cites sources under CC BY-NC 4.0, CC BY-NC-ND 3.0 and 4.0, and "All rights reserved", beside others under CC0.
Such a fixture, committed to an Apache-2.0 repository, would appear to be offered under terms that its owners never granted.

## Decision Drivers

- Every file's copyright holder and license must be machine-readable and checked by the gate.
- A file most likely to be copied out of the repository on its own should keep its notice.
- Configuration and documentation files should hold only their content.
- No pattern may give a third-party file our license by mistake.
- Test data must be redistributable without conditions, and never Apache-2.0 ([ADR 0006](0006-data-is-never-apache-licensed.md)).
- The checks must run offline, in the local gate, with tools outside the runtime closure ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).

## Prior Art and Market

The Linux kernel adopted SPDX identifiers across its source tree.
Its [license rules](https://docs.kernel.org/process/license-rules.html) say that boilerplate license texts "are hard to validate for tools" and that "The Linux kernel requires the precise SPDX identifier in all source files".
The identifier goes on "the first possible line in a file which can contain a comment".
The kernel's first round of SPDX markings arrived in November 2017: Linus Torvalds wrote in the [announcement of the eighth release candidate of Linux 4.14](https://lists.openwall.net/linux-kernel/2017/11/05/226) that he took "the first round of SPDX markings (nicely scriptable and legible license tags)".
He also noted that those one-line SPDX additions "do kind of obscure the real changes".
That round's [commit](https://github.com/torvalds/linux/commit/b24413180f5600bcb3bb70fbed5cf186b60864bd) took "The 4.13 kernel" as "the starting point of the analysis with 60,537 files assessed" and added `GPL-2.0` identifiers to the files that had no license information.
According to [an LWN.net report](https://lwn.net/Articles/739183/), the kernel had "over 12,000 kernel source files that did not have any license information at all".

The REUSE project itself prefers headers: its [Frequently Asked Questions page](https://reuse.software/faq/) says that the information "should be as close to the data as possible" and that "Putting a header in every single file is a necessary evil".
The same page advises: "Where possible, you should add REUSE headers to every file".
The page also names the cases for central annotation, such as files you are not allowed to edit "because they are test files, or come from a third party".
Projects apply that preference: [KDE's licensing policy](https://community.kde.org/Policies/Licensing_Policy) applies REUSE 3.0 and requires SPDX identifiers or license headers in each source file.
The [curl](https://daniel.haxx.se/blog/?p=19393) project too became "100% REUSE compliant" in June 2022 and added "a CI job that verifies that we remain compliant".
Debian's [machine-readable copyright format](https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/), Debian Enhancement Proposal 5, is the format of the central file that REUSE calls `.reuse/dep5`, which `REUSE.toml` replaces.

The [`reuse` tool](https://github.com/fsfe/reuse-tool) checks a project ("Verify the project for REUSE compliance"), writes "an SPDX Document of all files in the project", and converts `.reuse/dep5` to `REUSE.toml`.
Its source code is GPL-3.0-or-later and its documentation CC-BY-SA-4.0.

A second tool in the gate, Ruff's [`CPY001`](https://docs.astral.sh/ruff/rules/missing-copyright-notice/) rule, checks Python files for a copyright notice, searching only "the first 4096 bytes"; its default pattern, `(?i)Copyright\s+((?:\(C\)|©)\s+)?\d{4}...`, does not match an SPDX line, so a project using SPDX headers sets `notice-rgx`.

| Project | Where each file's terms live | Checked by |
| --- | --- | --- |
| Linux kernel | An SPDX identifier on the first line that can hold a comment, in every source file | Not stated in the cited pages |
| KDE | SPDX identifiers or license headers in each source file, REUSE 3.0 | Not stated in the cited pages |
| curl | REUSE compliant since June 2022, with clear terms "for every single file" as the goal | A CI job that verifies compliance |
| Debian packages | One central `debian/copyright` file in the format of Debian Enhancement Proposal 5 | Not stated in the cited pages |
| Provsnap | Headers in Python files; everything else in `REUSE.toml` by name or file type | `reuse lint` and Ruff `CPY001` in `pixi run check`, plus the fixture-license guard |

With every file covered, companies evaluating provsnap, and their legal reviewers, can generate an SPDX document for the whole repository with `reuse spdx` instead of reading files one by one.
The SPDX specification notes that identifying licenses "is critical for both reporting purposes and license compliance".

The fixture rule also matters to data publishers and users: a test file in our repository will never relabel their data as Apache-2.0.

## Considered Options

1. SPDX headers in Python files only, `REUSE.toml` for everything else, and CC0 or public-domain fixtures (chosen).
2. The two SPDX lines in every file.
3. No per-file headers at all, with Python covered by `REUSE.toml` too.
4. One pattern for the whole tree, such as `**`.
5. Recorded provider responses as fixtures.

## Decision Outcome

We chose headers in Python files and `REUSE.toml` for the rest.
This split makes every file's terms machine-readable and checked, keeps the notice in the files we expect to be copied out alone most often, and keeps the other files free of boilerplate.
The `REUSE.toml` patterns each name one kind of file, so the split cannot give a third-party fixture our license.
CC0 or public-domain fixtures meet the data-license driver, which recorded responses cannot.

### Rules

- The repository follows the REUSE specification, checked by `reuse lint` in the local gate.
- Every Python file starts with the two lines below, with the year the file was created.
  Ruff's `CPY001` rule checks the header of every Python file, with a `notice-rgx` in `ruff.toml` that matches these two lines, after an optional shebang line.
- Every other file we write carries no header, except `CHANGELOG.md`, which keeps its header in an HTML comment, because it is written by hand when a change is merged into `dev` ([ADR 0053](0053-commit-messages-and-changelog.md)).
  `REUSE.toml` gives each file's copyright and license instead, by name or by a pattern that names one kind of file, such as `docs/**/*.md` or `tests/**/README.md`.
  No pattern may match both a test fixture and our own code or documentation, and a test fails if one does.
- Committed test fixtures are synthetic, or come from sources under CC0 or public-domain terms.
  Code, documentation, and the specification text are Apache-2.0, and data never is, so a fixture is CC0-1.0 or public domain ([ADR 0006](0006-data-is-never-apache-licensed.md)).
  `REUSE.toml` names each fixture's license, and a test fails if any file under `tests/` that is neither a Python source nor a `README.md` lacks an entry or has a license other than CC0-1.0 or `LicenseRef-public-domain`.

The header of a Python file:

<!-- REUSE-IgnoreStart -->

```text
# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
```

<!-- REUSE-IgnoreEnd -->

### Consequences

- Good: every file's terms are machine-readable, and `reuse spdx` can produce an SPDX document for the whole repository.
- Good: a new file that neither carries a header nor matches an entry fails the gate, so no new file goes unlabeled.
- Good: configuration and documentation files hold only their content, and their license sits in one place.
- Bad: a file other than a Python file, copied out of the repository on its own, loses its copyright and license notice, which a Python file keeps.
- Bad: fixtures cost more effort: realistic test data must be synthesized, or found under CC0 or public-domain terms, instead of recorded from a provider.
- Bad: text that looks like a notice without being one, such as the example header above, must sit between REUSE ignore markers, which the specification allows only for text that is not "valid Licensing Information".
- Neutral: `reuse` itself is licensed GPL-3.0-or-later.
  It runs only as a separate development tool, which [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md) allows; provsnap never imports, depends on, or distributes it.
- Risk: a new kind of file needs a new entry in `REUSE.toml`; until it has one, `reuse lint` fails, which is the intended signal.

### Confirmation

- `pixi run reuse` (`reuse lint`) runs in `pixi run check` and in the `pre-commit` hooks.
- `pixi run lint` runs Ruff, whose `CPY001` rule and `notice-rgx` in `ruff.toml` check every Python header.
- `tests/_guards/fixture_licenses.py`, run by `tests/unit/test_conventions.py`, fails an unannotated fixture and a fixture with a license other than `CC0-1.0` or `LicenseRef-public-domain`.
  It also fails an entry that matches both a fixture and a Python source or README under `tests/`, and a nested `REUSE.toml` below `tests/` ([ADR 0045](0045-test-guards.md)).
- `tests/unit/test_copyright_holder.py` checks that every copyright line in the repository, in headers, `REUSE.toml`, and `NOTICE`, names Scienting as the holder.

## Pros and Cons of the Options

### SPDX Headers in Python Files Only, `REUSE.toml` for the Rest

- Good, because the files we expect to be copied out alone most often, the Python modules, carry their own notice.
- Good, because Markdown, TOML, YAML, and JSON files hold only their content.
- Bad, because it departs from the REUSE FAQ's advice to add headers "to every file" where possible.
- Neutral, because `REUSE.toml` must list each file or file type explicitly.

### The Two SPDX Lines in Every File

As first decided.

- Good, because it follows the REUSE recommendation and the kernel's practice, and every file keeps its statement wherever it goes.
- Bad, because each Markdown and configuration file then opened with a comment that repeated the same two lines, and we chose to keep those lines out.
- Bad, because some formats, such as JSON fixtures, cannot carry a comment and need central entries anyway.

### No Per-File Headers at All

Python covered by `REUSE.toml` too.

- Good, because all licensing information would sit in one file.
- Bad, because a Python file is the one we expect to be copied out alone most often, so it keeps its header.

### One Pattern for the Whole Tree

Such as `**`.

- Good, because one entry would cover every file.
- Bad, because it would give any third-party file placed under `tests/` our license by mistake.

### Recorded Provider Responses as Fixtures

As first planned.

- Good, because fixtures would match real responses exactly.
- Bad, because they would commit third-party text whose terms vary from source to source, even within one record, as the aspirin record shows.

## Open Questions and Further Research

- `LicenseRef-public-domain` asserts a public-domain status that can depend on the country.
  The Medical Subject Headings entry in the [aspirin record](https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/2244/JSON) states that works of the US government "are not subject to copyright protection in the United States" and says nothing about other countries.
  Before the first such fixture is committed, we should get a legal opinion on whether `LicenseRef-public-domain` is safe for a repository used worldwide, or whether CC0 alone should be allowed (research priority: high).
- The REUSE FAQ prefers a header "in every single file".
  Should Markdown documents that are likely to be copied out on their own, such as the lock-file specification, carry headers again?
  A look at how the specification is reused once it is published would tell us (research priority: low).
- The fixture-license guard trusts the license recorded for a fixture.
  A provenance note per fixture, saying how it was generated or where it came from, would let a reviewer check that the license is right (research priority: medium).
- SPDX 3.0 changes the specification's structure; we cite the file-tag annexes of SPDX 2.3.1.
  We should check whether the tags we use are unchanged in SPDX 3.0 and in the `reuse` tool's output (research priority: low).

## Related Decisions

- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): Apache-2.0, and why the GPL-licensed `reuse` tool may run as a development tool.
- [ADR 0006](0006-data-is-never-apache-licensed.md): data files are never Apache-2.0.
- [ADR 0045](0045-test-guards.md): the fixture-license guard.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the gate that runs `reuse lint`.
- [ADR 0053](0053-commit-messages-and-changelog.md): the hand-written changelog, which keeps its header.

## References

1. [Annex E: Using SPDX License List short identifiers in source files](https://spdx.github.io/spdx-spec/v2.3.1/using-SPDX-short-identifiers-in-source-files/).
   SPDX project (Linux Foundation), SPDX Specification 2.3.1.
   Accessed 2026-11-28.
2. [Annex H: SPDX file tags](https://spdx.github.io/spdx-spec/v2.3.1/file-tags/).
   SPDX project (Linux Foundation), SPDX Specification 2.3.1.
   Accessed 2026-11-28.
3. [REUSE Specification, Version 3.3](https://reuse.software/spec-3.3/).
   Free Software Foundation Europe, 2024-11-14.
   Accessed 2026-11-28.
4. [Frequently Asked Questions](https://reuse.software/faq/).
   Free Software Foundation Europe, REUSE, undated.
   Accessed 2026-11-28.
5. [PUG-View full record for compound 2244 (aspirin), JSON](https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/2244/JSON).
   PubChem, NCBI, response of 2026-11-28.
   Accessed 2026-11-28.
6. [Linux kernel licensing rules](https://docs.kernel.org/process/license-rules.html).
   The Linux kernel documentation, undated.
   Accessed 2026-11-28.
7. [Linux 4.14-rc8](https://lists.openwall.net/linux-kernel/2017/11/05/226).
   Linus Torvalds, linux-kernel mailing list, November 5, 2017.
   Accessed 2026-11-28.
8. [License cleanup: add SPDX GPL-2.0 license identifier to files with no license](https://github.com/torvalds/linux/commit/b24413180f5600bcb3bb70fbed5cf186b60864bd).
   Greg Kroah-Hartman, Linux kernel commit b24413180f56, 2017.
   Accessed 2026-11-28.
9. [SPDX identifiers in the kernel](https://lwn.net/Articles/739183/).
   Jonathan Corbet, LWN.net, November 16, 2017.
   Accessed 2026-11-28.
10. [Licensing Policy](https://community.kde.org/Policies/Licensing_Policy).
    KDE Community Wiki, last edited August 15, 2025.
    Accessed 2026-11-28.
11. [curl is REUSE compliant](https://daniel.haxx.se/blog/?p=19393).
    Daniel Stenberg, June 17, 2022.
    Accessed 2026-11-28.
12. [Machine-readable debian/copyright file](https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/).
    Debian Project, version 1.0.
    Accessed 2026-11-28.
13. [reuse-tool](https://github.com/fsfe/reuse-tool).
    Free Software Foundation Europe, version 6.3.0.
    Accessed 2026-11-28.
14. [missing-copyright-notice (CPY001)](https://docs.astral.sh/ruff/rules/missing-copyright-notice/).
    Astral, Ruff documentation, Ruff 0.17.6.
    Accessed 2026-11-28.
