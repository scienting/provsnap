# ADR 0005: Apache-2.0, Original Code, and a GPL-Free Runtime Closure

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap is licensed under the Apache License, Version 2.0, chosen over MIT and BSD for its explicit patent grant.
All code in the repository is original.
No package under any version of the GNU General Public License (GPL), Lesser General Public License (LGPL), or Affero General Public License (AGPL) may be in the runtime closure of the wheel or of any extra.
GPL-licensed development tools are allowed, because provsnap never imports, links, modifies, or conveys them, and none ships in the wheel, the sdist, or any extra.
The result is a tool that researchers and companies can adopt, embed, and redistribute under one permissive license with a patent grant, with no GPL-family obligation arriving through a dependency.
One weaker copyleft license does reach a closure: the MPL-2.0 packages of the `croissant` extra, under the Mozilla Public License, carry file-level conditions that reach only those packages' own files.

## Context and Problem Statement

Provsnap ships as a Python wheel with optional extras, and it is developed with tools that never ship with it.
Licenses in the GNU GPL family attach copyleft conditions, of varying reach, to software that includes or is combined with the licensed code.
The Free Software Foundation's reading is that a program that uses a GPL library must be released under a compatible license, "because the program actually links to the library.
As such, the terms of the GPL apply to the entire combination", and that the GPL draws no distinction between static and dynamic linking ([GNU General Public License FAQ](https://www.gnu.org/licenses/gpl-faq.html)).
The LGPL is weaker, "not a strong copyleft license, because it permits linking" ([GNU license list](https://www.gnu.org/licenses/license-list.html)), and it still sets conditions on how a combined work is conveyed ([GNU Lesser General Public License, version 3](https://www.gnu.org/licenses/lgpl-3.0.html)).
Licenses such as Apache-2.0, MIT, and BSD sit outside that family: they are permissive.

Licenses also differ on patents.
Apache-2.0 section 3 grants a perpetual, worldwide, nonexclusive, "no-charge, royalty-free, irrevocable (except as stated in this section) patent license" from each contributor, which terminates for anyone who institutes "patent litigation" claiming the work infringes ([Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)).
The Free Software Foundation writes that "The patent termination provision is a good thing, which is why we recommend the Apache 2.0 license for substantial programs" ([GNU license list](https://www.gnu.org/licenses/license-list.html)).
The MIT and BSD-3-Clause texts grant copyright permissions only and do not mention patents ([SPDX, MIT](https://spdx.org/licenses/MIT.html); [SPDX, BSD-3-Clause](https://spdx.org/licenses/BSD-3-Clause.html)).
On compatibility, Apache-2.0 is compatible with GPLv3 and incompatible with GPLv2 ([GNU license list](https://www.gnu.org/licenses/license-list.html); [Apache, GPL compatibility](https://www.apache.org/licenses/GPL-compatibility.html)), and "GPLv3 software cannot be included in Apache projects" ([Apache, GPL compatibility](https://www.apache.org/licenses/GPL-compatibility.html)).

License incompatibilities in PyPI mostly arrive through transitive dependencies.
A study of PyPI presented at the Automated Software Engineering conference (ASE) found license incompatibilities in 7.27% of package releases, and found that 61.3% of them were caused by transitive dependencies ([Xu et al., ASE 2023](https://arxiv.org/abs/2308.05942); [ASE 2023 program](https://conf.researchr.org/details/ase-2023/ase-2023-papers/63/Understanding-and-Remediating-Open-Source-License-Incompatibilities-in-the-PyPI-Ecosy)).
A rule about dependencies has to cover the whole closure of packages installed directly or transitively, not only the packages we name.

Such a rule also meets one of our development tools: the header checker `reuse` is licensed GPL-3.0-or-later ([reuse on PyPI](https://pypi.org/project/reuse/)).
A rule written as "no GPL dependencies" needs a precise boundary for that reason: which packages it covers, and which it does not.

## Decision Drivers

- Users and companies can adopt, embed, and redistribute provsnap under one permissive license.
- Users receive a patent grant from every contributor.
- No GPL-family obligation reaches a user through provsnap's dependencies, direct or transitive.
- The boundary of the rule is precise enough to check from package metadata.
- Development can still use the best available tools, whatever their license, when they never ship.
- The repository carries no inherited notices to track.

## Prior Art and Market

Most of the scientific Python packages in the table below, the ones provsnap builds on and others for comparison, are permissively licensed.

| Package | Role for provsnap | License as published |
| --- | --- | --- |
| NumPy | For comparison | `BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0` ([PyPI metadata](https://pypi.org/pypi/numpy/json)) |
| pandas | For comparison | BSD-3-Clause ([PyPI metadata](https://pypi.org/pypi/pandas/json)) |
| SciPy | For comparison | BSD License classifier, BSD 3-clause text ([PyPI metadata](https://pypi.org/pypi/scipy/json); [LICENSE.txt](https://github.com/scipy/scipy/blob/main/LICENSE.txt)) |
| scikit-learn | For comparison | BSD-3-Clause ([PyPI metadata](https://pypi.org/pypi/scikit-learn/json)) |
| pydantic | Runtime dependency | MIT ([license file](https://github.com/pydantic/pydantic/blob/main/LICENSE)) |
| pyarrow | Runtime dependency | Apache-2.0 ([PyPI metadata](https://pypi.org/pypi/pyarrow/json)) |
| httpx2 | Runtime dependency | BSD-3-Clause ([PyPI](https://pypi.org/project/httpx2/)) |
| httpx | Fallback HTTP client | BSD-3-Clause ([PyPI](https://pypi.org/project/httpx/)) |
| anyio | Runtime dependency | MIT ([PyPI](https://pypi.org/project/anyio/)) |
| typer | Runtime dependency | MIT ([PyPI](https://pypi.org/project/typer/)) |
| `rfc8785` | Runtime dependency | Apache classifier; Apache-2.0 on GitHub ([PyPI metadata](https://pypi.org/pypi/rfc8785/json); [repository](https://github.com/trailofbits/rfc8785.py)) |
| mlcroissant | `croissant` extra | No license in PyPI metadata; Apache-2.0 in the repository ([PyPI metadata](https://pypi.org/pypi/mlcroissant/json); [repository](https://github.com/mlcommons/croissant)) |
| certifi | In the `croissant` extra's closure | MPL-2.0 ([PyPI](https://pypi.org/project/certifi/)) |
| tqdm | In the `croissant` extra's closure | `MPL-2.0 AND MIT` ([PyPI](https://pypi.org/project/tqdm/)) |
| BioServices | Excluded | GPLv3 ([PyPI metadata](https://pypi.org/pypi/bioservices/json); [license file](https://raw.githubusercontent.com/cokelaer/bioservices/main/LICENSE)) |
| reuse | Development tool only | Original code GPL-3.0-or-later; distribution `Apache-2.0 AND CC0-1.0 AND CC-BY-SA-4.0 AND GPL-3.0-or-later` ([PyPI](https://pypi.org/project/reuse/); [PyPI metadata](https://pypi.org/pypi/reuse/json)) |
| `python-debian` | Development tool only, through `reuse` | GPL-2.0-or-later ([PyPI metadata](https://pypi.org/pypi/python-debian/json)) |

The license choices of comparable tools vary.
BioServices, which "provides access to about 40 Web Services" ([BioServices documentation](https://bioservices.readthedocs.io/en/main/)), is distributed under GPLv3, so an Apache-2.0 tool cannot depend on it without taking on its terms.
MPL-2.0 sits between the two families: its copyleft "applies to any files" that contain MPL-licensed code, and a larger work may combine MPL files with code under other terms ([MPL 2.0 FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/)).

The metadata of the packages in the table is uneven: NumPy publishes a compound SPDX (Software Package Data Exchange) expression, SciPy and `rfc8785` publish only classifiers, and mlcroissant publishes nothing.
SPDX gives the vocabulary for checking it: the SPDX License List names each license ([SPDX License List](https://spdx.org/licenses/)).
License expressions combine identifiers with `AND`, `OR`, and `WITH`, with `LicenseRef-` for licenses outside the list ([SPDX 3.0.1, Annex B](https://spdx.github.io/spdx-spec/v3.0.1/annexes/spdx-license-expressions/)).
Tools such as `pip-licenses` can fail a build on a forbidden license with `--fail-on` or `--allow-only` ([pip-licenses](https://pypi.org/project/pip-licenses/)).

For the market, we expect the license to matter most to companies.
A pharmaceutical or AI drug-discovery team that embeds provsnap in an internal pipeline, or a vendor that ships it to clients, can do so under Apache-2.0 without releasing its own code, and receives a patent license from every contributor.

## Considered Options

1. Apache-2.0, original code, no GPL-family package in any runtime closure, GPL development tools allowed (chosen).
2. BioServices as a dependency.
3. Excluding GPL-licensed development tools as well.
4. Other licenses for provsnap itself: MIT, BSD-3-Clause, MPL-2.0, LGPL, or GPL.

## Decision Outcome

We chose option 1.
It gives users one permissive license with a patent grant and keeps GPL-family copyleft out of everything that reaches them.
It also draws the boundary at what ships, so that development tools that never reach users remain usable.

### Rules

- Provsnap is licensed under the Apache License, Version 2.0.
  We chose it over MIT and BSD for its explicit patent grant: each contributor licenses any of its patents that its contribution necessarily infringes, and that license ends for anyone who files a patent suit claiming the work infringes.
  MIT and BSD say nothing about patents.
- All code in the repository is original, written for provsnap.
  No source code is copied in from other projects, so the `NOTICE` file carries only provsnap's own notice, and there are no inherited notices to track.
- No GPL-family package may be in the runtime closure of the wheel or of any extra.
  GPL-family means any version of the GNU GPL, LGPL, or AGPL.
  The runtime closure is the set of Python distributions that the wheel's declared requirements bring in, directly or transitively, and likewise for each extra, such as `croissant`.
  The Python interpreter and the system libraries beneath it are not part of it.
- GPL-licensed development tools are allowed, because provsnap never imports, links, modifies, or conveys them, and none is in the wheel, the sdist, or any extra.
  Today the only such tools are `reuse` and its dependency `python-debian` (GPL-2.0-or-later), which run in their own process.
- No development tool ships in the wheel, the sdist, or any extra.
- BioServices, a GPL-licensed Python client for bioinformatics web services, stays out under this rule, as does any other package under a GPL-family license.

### Consequences

- Good: no GPL-family Python distribution is in the runtime closure of the wheel or of any extra.
- Good: at the time of writing, the direct runtime dependencies are all permissively licensed: `anyio` (MIT), `httpx2` (BSD-3-Clause), `pydantic` (MIT), `pyarrow` (Apache-2.0), `rfc8785` (Apache-2.0), and `typer` (MIT).
  The `croissant` extra adds `mlcroissant`, which its repository and its conda-forge package give as Apache-2.0 and whose PyPI metadata names no license.
- Neutral: the `croissant` extra's closure includes two packages under MPL-2.0, a weak copyleft license whose conditions apply file by file: `certifi`, and `tqdm`, which is under MPL-2.0 and MIT.
  MPL-2.0 is not in the GPL family, so the rule allows them.
- Neutral: native libraries that `conda` installs into an environment are outside the rule, which governs Python distributions.
  Some carry GPL-family licenses, such as readline (GPL-3.0-only), the GNU Compiler Collection (GCC) runtime libraries (GPL-3.0-only with the GCC runtime library exception), and libiconv (LGPL-2.1-only).
  The GCC exception exists "to allow compilation of non-GPL (including proprietary) programs to use" the runtime library ([GCC Runtime Library Exception](https://www.gnu.org/licenses/gcc-exception-3.1.html)).
- Bad: every new runtime dependency, with the transitive dependencies it brings, must meet the rule before it is added.
  The rule can be checked from package metadata, and a gate that lists the license of every distribution in each runtime closure, and fails on a GPL-family one, is planned.
  That gate reads the runtime closures only, so development tools are outside its scope by design.
- Bad: a capability that only a GPL-family package provides must be written in-house or done without.
- Bad: copying code in from another project, even under a permissive license, would bring a notice to carry and would need a new record.
- Good: Apache-2.0 includes an express patent license from each contributor, and a `NOTICE` mechanism for attribution, whose contents "are for informational purposes only and do not modify the License" ([Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)).
- Bad: Apache-2.0 is incompatible with GPLv2, so GPLv2-only projects cannot incorporate provsnap.
- Risk: package metadata can be missing or wrong, as mlcroissant's is, so a metadata-only gate could pass a GPL-family package or fail a permissive one.
  The planned gate would need a reviewed list of overrides for packages whose metadata is incomplete.

### Confirmation

- `pyproject.toml` declares `license = "Apache-2.0"` and `license-files = ["LICENSE", "NOTICE"]`.
- `reuse lint` runs in `pixi run check` and checks that every file states its license ([ADR 0047](0047-reuse-and-spdx-headers.md)).
- The planned closure gate is not yet written; each new runtime dependency is checked by hand in review of its batch until the gate exists.
- That no development tool ships is visible in the built wheel and sdist, which `pixi run smoke-install` builds fresh and installs into clean environments.

## Pros and Cons of the Options

### Apache-2.0, Original Code, a GPL-Free Runtime Closure

- Good, because users get a permissive license and a patent grant from every contributor.
- Good, because the boundary at what ships is precise and can be checked from metadata.
- Good, because development tools are chosen on merit, whatever their license.
- Bad, because the rule excludes some useful libraries, such as BioServices.
- Bad, because it costs a check on every new dependency's closure.

### BioServices as a Dependency

BioServices is a GPL-licensed client for about 40 bioinformatics web services.

- Good, because it already covers many services provsnap might fetch from.
- Bad, because it is GPLv3, so importing it would bring GPL terms to every user of provsnap; the design plan excludes it by name.
- Bad, because provsnap needs a narrow fetch-and-hash path per source, not broad API coverage.

### Excluding GPL-Licensed Development Tools as Well

- Good, because the rule would be simpler to state.
- Bad, because our license-header check under the REUSE specification relies on `reuse` ([ADR 0047](0047-reuse-and-spdx-headers.md)), and we would lose it or have to rewrite it.
- Neutral, because `reuse` runs as a separate development process and is absent from the wheel, the sdist, and every extra, so it reaches no user of provsnap.
  The Free Software Foundation's FAQ says that "the copyright on the editors and tools does not cover the code you write" ([GNU General Public License FAQ](https://www.gnu.org/licenses/gpl-faq.html)).

### Other Licenses for Provsnap Itself

None of these licenses was weighed when the license was chosen: Apache-2.0 has been our license from the start.
We compare them here for readers.

- MIT or BSD-3-Clause: good, because they are shorter and as permissive; bad, because they grant no patent license.
- MPL-2.0: good, because it has a patent grant and keeps changes to our files open; bad, because file-level copyleft adds a condition that companies must track, for little gain in a tool of this kind.
- LGPL or GPL: good, because they keep derivatives open; bad, because they could deter the companies and vendors we want to adopt provsnap, and the GPL's reach would cover any program that imports it.

## Open Questions and Further Research

- How to build the closure gate: from installed distribution metadata, from `pixi.lock`, or with a tool such as `pip-licenses --fail-on`.
  It matters because metadata is uneven (mlcroissant names no license; SciPy and `rfc8785` use classifiers only), and a gate that reads incomplete metadata can pass or fail the wrong packages.
  We would prototype it on the current closures and compare its output with a hand audit.
  (research priority: high)
- Whether BioServices is GPL-3.0-only or GPL-3.0-or-later; its metadata says only "GPLv3".
  The answer does not change the decision, since both are excluded.
  (research priority: low)
- Whether the patent grant matters to the companies that adopt provsnap, in practice.
  We would ask in interviews with them whether their legal teams treat Apache-2.0 differently from MIT.
  (research priority: low)
- Whether contribution terms, a contributor license agreement or a Developer Certificate of Origin, are needed before outside contributions, which affects how the patent grant is documented; the choice is undecided.
  (research priority: medium)

## Related Decisions

- [ADR 0006](0006-data-is-never-apache-licensed.md): data files are never Apache-2.0.
- [ADR 0047](0047-reuse-and-spdx-headers.md): REUSE and SPDX headers, checked by `reuse`.
- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the toolchain, including the development tools this record allows.
- [ADR 0032](0032-httpx2-behind-one-transport-module.md): the HTTP client, a runtime dependency.
- [ADR 0002](0002-the-lockfile-is-the-product.md): the tool is free, which the license makes possible to adopt widely.

## References

1. [Frequently Asked Questions about the GNU Licenses](https://www.gnu.org/licenses/gpl-faq.html).
   Free Software Foundation, updated 2026-01-13.
   Accessed 2026-11-28.
2. [Various Licenses and Comments about Them](https://www.gnu.org/licenses/license-list.html).
   Free Software Foundation, updated 2026-04-22.
   Accessed 2026-11-28.
3. [GNU Lesser General Public License v3.0](https://www.gnu.org/licenses/lgpl-3.0.html).
   Free Software Foundation, version 3, 2007-06-29.
   Accessed 2026-11-28.
4. [Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0).
   The Apache Software Foundation, January 2004.
   Accessed 2026-11-28.
5. [MIT License](https://spdx.org/licenses/MIT.html).
   SPDX Workgroup.
   Accessed 2026-11-28.
6. [BSD 3-Clause "New" or "Revised" License](https://spdx.org/licenses/BSD-3-Clause.html).
   SPDX Workgroup.
   Accessed 2026-11-28.
7. [Apache License v2.0 and GPL Compatibility](https://www.apache.org/licenses/GPL-compatibility.html).
   The Apache Software Foundation, undated.
   Accessed 2026-11-28.
8. [Understanding and Remediating Open-Source License Incompatibilities in the PyPI Ecosystem](https://arxiv.org/abs/2308.05942).
   Weiwei Xu, Hao He, Kai Gao, and Minghui Zhou, arXiv v1, 2023-08-11.
   Accessed 2026-11-28.
9. [ASE 2023 Research Papers: Understanding and Remediating Open-Source License Incompatibilities in the PyPI Ecosystem](https://conf.researchr.org/details/ase-2023/ase-2023-papers/63/Understanding-and-Remediating-Open-Source-License-Incompatibilities-in-the-PyPI-Ecosy).
   ASE 2023, researchr.org.
   Accessed 2026-11-28.
10. [reuse](https://pypi.org/project/reuse/).
    PyPI, version 6.3.0, 2026-10-30.
    Accessed 2026-11-28.
11. [reuse, PyPI JSON metadata](https://pypi.org/pypi/reuse/json).
    PyPI, version 6.3.0.
    Accessed 2026-11-28.
12. [numpy, PyPI JSON metadata](https://pypi.org/pypi/numpy/json).
    PyPI, version 2.5.5.
    Accessed 2026-11-28.
13. [pandas, PyPI JSON metadata](https://pypi.org/pypi/pandas/json).
    PyPI, version 3.1.1.
    Accessed 2026-11-28.
14. [scipy, PyPI JSON metadata](https://pypi.org/pypi/scipy/json).
    PyPI, version 1.18.1.
    Accessed 2026-11-28.
15. [SciPy LICENSE.txt](https://github.com/scipy/scipy/blob/main/LICENSE.txt).
    SciPy Developers, GitHub.
    Accessed 2026-11-28.
16. [scikit-learn, PyPI JSON metadata](https://pypi.org/pypi/scikit-learn/json).
    PyPI, version 1.9.1.
    Accessed 2026-11-28.
17. [pydantic LICENSE](https://github.com/pydantic/pydantic/blob/main/LICENSE).
    Pydantic, GitHub.
    Accessed 2026-11-28.
18. [pyarrow, PyPI JSON metadata](https://pypi.org/pypi/pyarrow/json).
    PyPI, version 26.0.1.
    Accessed 2026-11-28.
19. [httpx2](https://pypi.org/project/httpx2/).
    PyPI, version 2.16.2, 2026-11-16.
    Accessed 2026-11-28.
20. [httpx](https://pypi.org/project/httpx/).
    PyPI, version 0.29.0, 2026-11-26.
    Accessed 2026-11-28.
21. [anyio](https://pypi.org/project/anyio/).
    PyPI, version 4.16.0.
    Accessed 2026-11-28.
22. [typer](https://pypi.org/project/typer/).
    PyPI, version 0.29.3.
    Accessed 2026-11-28.
23. [rfc8785, PyPI JSON metadata](https://pypi.org/pypi/rfc8785/json).
    PyPI, version 0.1.4.
    Accessed 2026-11-28.
24. [trailofbits/rfc8785.py](https://github.com/trailofbits/rfc8785.py).
    Trail of Bits, GitHub.
    Accessed 2026-11-28.
25. [mlcroissant, PyPI JSON metadata](https://pypi.org/pypi/mlcroissant/json).
    PyPI, version 1.1.1.
    Accessed 2026-11-28.
26. [mlcommons/croissant](https://github.com/mlcommons/croissant).
    MLCommons, GitHub.
    Accessed 2026-11-28.
27. [certifi](https://pypi.org/project/certifi/).
    PyPI, version 2026.11.20.
    Accessed 2026-11-28.
28. [tqdm](https://pypi.org/project/tqdm/).
    PyPI, version 4.70.1.
    Accessed 2026-11-28.
29. [bioservices, PyPI JSON metadata](https://pypi.org/pypi/bioservices/json).
    PyPI, version 1.16.1.
    Accessed 2026-11-28.
30. [BioServices LICENSE](https://raw.githubusercontent.com/cokelaer/bioservices/main/LICENSE).
    BioServices project, GitHub.
    Accessed 2026-11-28.
31. [python-debian, PyPI JSON metadata](https://pypi.org/pypi/python-debian/json).
    PyPI, version 1.1.1.
    Accessed 2026-11-28.
32. [BioServices documentation](https://bioservices.readthedocs.io/en/main/).
    BioServices project, version 1.16.1, 2026-11-23.
    Accessed 2026-11-28.
33. [MPL 2.0 FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/).
    Mozilla, last updated 2024-01-30.
    Accessed 2026-11-28.
34. [SPDX License List](https://spdx.org/licenses/).
    SPDX, version 3.29.0, 2026-09-16.
    Accessed 2026-11-28.
35. [SPDX Specification 3.0.1, Annex B: SPDX license expressions](https://spdx.github.io/spdx-spec/v3.0.1/annexes/spdx-license-expressions/).
    SPDX project, Linux Foundation, version 3.0.1.
    Accessed 2026-11-28.
36. [pip-licenses](https://pypi.org/project/pip-licenses/).
    PyPI, version 5.5.5, 2026-03-28.
    Accessed 2026-11-28.
37. [GCC Runtime Library Exception](https://www.gnu.org/licenses/gcc-exception-3.1.html).
    Free Software Foundation, version 3.1, 2009-03-31.
    Accessed 2026-11-28.
