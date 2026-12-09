# ADR 0007: Linux and Mac Platforms, Python 3.12 to 3.15

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap supports Python 3.12 or later, tested on CPython 3.12, 3.13, 3.14, and 3.15 on Linux.
Linux (`linux-64`) is supported and tested, macOS (`osx-64` and `osx-arm64`) is supported but untested, Windows is not supported, and `linux-aarch64` is not supported in 0.1.
We chose the 3.12 floor for its typing syntax, PEP 695 type parameters and `type` aliases, which keep a fully typed codebase readable.
We limit platforms to POSIX systems because the store and the development tools rely on POSIX file and process semantics.

## Context and Problem Statement

Provsnap's store depends on POSIX file semantics, such as atomic renames.
Python documents that a successful `os.replace` "will be an atomic operation (this is a POSIX requirement)", and that the call may fail when source and target are on different filesystems ([Python docs, `os.replace`](https://docs.python.org/3/library/os.html)).
The development tools add a second POSIX dependency: the mutation tester `mutmut` relies on `fork`, which only POSIX systems provide.
The README of the version we pin, 3.8.1, says "Mutmut must be run on a system with `fork` support" and that on Windows "you must run inside WSL", the Windows Subsystem for Linux ([mutmut README at 3.8.1](https://raw.githubusercontent.com/boxed/mutmut/3.8.1/README.rst)).
mutmut 3.9.0, released on 2026-11-28, added "Run natively on Windows", through a new `spawn` mode ([mutmut changelog](https://raw.githubusercontent.com/boxed/mutmut/main/HISTORY.rst)), so the constraint is a property of the version we pin.

Provsnap's determinism claim also has to hold across interpreter versions, because outputs such as gzip streams already differ between Python 3.12 and 3.15 for the same input and settings.
The Python documentation records three such changes.
In 3.11 and 3.12 the gzip header's operating-system byte could be "a value other than 255" supplied by zlib, and from 3.13 it "is guaranteed to be set to 255".
In 3.14 `mtime` "now defaults to 0", and in 3.15 "The default compression level was reduced to 6 (down from 9)" ([Python docs, `gzip`](https://docs.python.org/3/library/gzip.html)).
The Windows builds of 3.14 also moved to `zlib-ng` ([What's New in Python 3.14](https://docs.python.org/3/whatsnew/3.14.html)), so compressed bytes depend on how the interpreter was built.
These differences are why provsnap hashes logical content rather than containers, and why it must be tested on every supported interpreter.

The versions themselves follow a fixed calendar.
Under PEP 602, a feature release ships every October and each version gets five years of support ([PEP 602](https://peps.python.org/pep-0602/)).
Python 3.12 was released on 2023-10-02 and is in security-fix status until 2028-10; 3.13 reaches end of life in 2029-10, 3.14 in 2030-10, and 3.15, released on 2026-10-09, in 2031-10 ([Status of Python versions](https://devguide.python.org/versions/); [PEP 790](https://peps.python.org/pep-0790/)).

Provsnap is also sized for one developer and one workstation, with no hosted infrastructure.

The question is which interpreters and operating systems provsnap promises to work on, which of those promises we test, and what we say about the rest.

## Decision Drivers

- The determinism claim is tested on every interpreter we support.
- A fully typed codebase stays readable.
- Provsnap reaches researchers and companies whose environments lag behind the newest Python.
- The store can rely on POSIX paths and atomic renames.
- The test matrix fits one developer and a local gate, without paid CI minutes we do not need.
- Every platform we name is either tested or stated as untested; nothing is implied.
- Adding a platform later needs no redesign.

## Prior Art and Market

**Python version policy:** The scientific Python community's SPEC 0 (Scientific Python Ecosystem Coordination) recommends that "Support for Python versions be dropped 3 years after their initial release".
That rule puts the end of the window for 3.12 at 2026-10-01, and SPEC 0 lists Python 3.12 for dropping in "2026 - Quarter 4" ([SPEC 0](https://scientific-python.org/specs/spec-0000/)).
SPEC 0 is endorsed by NumPy, SciPy, matplotlib, xarray, and others ([SPEC 0](https://scientific-python.org/specs/spec-0000/)).
NumPy's older NEP 29, a NumPy Enhancement Proposal now marked as superseded by SPEC 0, used a 42-month window, under which 3.12 could be dropped on 2027-04-02 ([NEP 29](https://numpy.org/neps/nep-0029-deprecation_policy.html)).
A 3.12 floor in November 2026 is more conservative than SPEC 0, and well inside CPython's own support for 3.12, which runs to 2028-10.

**Typing features by version:** PEP 695 added type-parameter syntax and the `type` statement in Python 3.12 ([PEP 695](https://peps.python.org/pep-0695/); [What's New in Python 3.12](https://docs.python.org/3/whatsnew/3.12.html)).
PEP 696, defaults for type parameters, and PEP 702, `@warnings.deprecated()`, arrived in 3.13 ([PEP 696](https://peps.python.org/pep-0696/); [PEP 702](https://peps.python.org/pep-0702/)).

**Platforms in the ecosystem:** CPython's PEP 11 lists x86_64 Linux, AArch64 Linux, and AArch64 macOS among its Tier 1 platforms, and Intel macOS (`x86_64-apple-darwin`) at Tier 2 ([PEP 11](https://peps.python.org/pep-0011/)).
Distributors choose platforms differently: conda-forge builds new feedstocks for `linux-64`, `osx-64`, and `win-64` by default, with `linux-aarch64` and `linux-ppc64le` opted in per feedstock ([conda-forge, Enable additional architectures](https://conda-forge.org/docs/how-to/advanced/enable-archs/)); its Python 3.15.2 package is built for `linux-64`, `osx-64`, `osx-arm64`, and `linux-aarch64` ([anaconda.org, conda-forge `python`](https://api.anaconda.org/package/conda-forge/python)).
conda-forge raised its minimum macOS to 11.0 in February 2026 ([conda-forge news, 2026-02-06](https://conda-forge.org/news/2026/02/06/macOS-11/)) and has announced no end to `osx-64` ([conda-forge news](https://conda-forge.org/news/)).
Homebrew moved Intel macOS to Tier 3 from September 2026 and will not run on Intel at all from September 2027 ([Homebrew 5.0.0](https://brew.sh/2025/11/12/homebrew-5.0.0/)).
Locking differs from building: pixi solves every platform listed in a workspace's `platforms` and records them all in its lockfile, so a Linux machine locks the macOS package sets too ([pixi manifest reference](https://pixi.sh/latest/reference/pixi_manifest/); [pixi multi-platform configuration](https://pixi.sh/latest/workspace/multi_platform_configuration/)).

**What users run:** Linux was used by 59% of the more than 30,000 respondents to the 2024 Python Developers Survey, Windows by 58%, and macOS by 27%, with more than one answer allowed ([Python Developers Survey 2024](https://lp.jetbrains.com/python-developers-survey-2024/)).
In a second survey, Stack Overflow's of 2025, professional developers reported Windows 49.5%, macOS 32.9%, Ubuntu 27.7%, and WSL 16.8% ([Stack Overflow Developer Survey 2025](https://survey.stackoverflow.co/2025/technology/)).
Windows is a large share of possible users in both surveys, and we have no survey specific to computational biology or drug-discovery teams.

**Arm on Linux:** Arm states that Graviton has been more than half of new AWS CPU capacity for three years running, a vendor figure ([Arm newsroom, 2025-12-04](https://newsroom.arm.com/blog/arm-converged-ai-data-center-aws-graviton5)).
The JUPITER supercomputer's booster uses close to 24,000 NVIDIA GH200 chips with Arm Neoverse cores, by NVIDIA's own account ([NVIDIA newsroom, 2023-11-13](https://nvidianews.nvidia.com/news/nvidia-grace-hopper-superchip-powers-jupiter-defining-a-new-class-of-supercomputers-to-propel-ai-for-scientific-discovery)).

**CI cost:** GitHub prices standard hosted runners per minute: $0.006 for Linux x64, $0.005 for Linux `arm64`, $0.010 for Windows, and $0.062 for macOS, so a macOS minute costs about ten times a Linux minute ([GitHub, Actions runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing)).
Standard runners are free in public repositories ([GitHub, How use is measured](https://docs.github.com/en/billing/concepts/product-billing/github-actions)), and `arm64` standard runners have been available to private repositories since 2026-01-29 ([GitHub changelog, 2026-01-29](https://github.blog/changelog/2026-01-29-arm64-standard-runners-are-now-available-in-private-repositories)).

The table below sets provsnap against these policies and projects.

| Policy or project | Python floor rule | Platforms |
| --- | --- | --- |
| CPython (PEP 602, PEP 11) | Five years of support per version | Tier 1 includes x86_64 and AArch64 Linux, AArch64 macOS; Intel macOS Tier 2 |
| SPEC 0 | Drop a version 3 years after release; 3.12 in 2026 Q4 | Not specified |
| NEP 29 (superseded) | 42 months; 3.12 from 2027-04-02 | Not specified |
| conda-forge | Builds 3.15; dropped 3.10 in August 2026 ([conda-forge news](https://conda-forge.org/news/)) | `linux-64`, `osx-64`, `win-64` by default; `linux-aarch64` opt-in |
| Homebrew | Not applicable | Intel macOS Tier 3 from September 2026 |
| Provsnap | 3.12 floor, 3.12 to 3.15 tested | `linux-64` tested; `osx-64`, `osx-arm64` untested; no Windows; no `linux-aarch64` in 0.1 |

## Considered Options

1. A 3.12 floor, every version from 3.12 to 3.15 tested on Linux, macOS supported but untested, no Windows, no `linux-aarch64` in 0.1 (chosen).
2. A 3.13 floor.
3. Testing only the ends of the range, Python 3.12 and 3.15.
4. macOS in CI, whether on every push, on `dev` only, or nightly.
5. Windows support.
6. Support for `linux-aarch64` in 0.1.

## Decision Outcome

We chose option 1.
It tests the determinism claim on every interpreter we support, keeps the codebase on modern typing syntax, keeps provsnap's reach into environments that lag on Python versions, and states plainly that macOS is untested.

### Rules

- **Python:** 3.12 or later, declared as `requires-python = ">=3.12"`.
  We chose the 3.12 floor for its typing syntax: PEP 695 type parameters and `type` aliases keep a fully typed codebase readable.
  The tests then run on CPython 3.12, 3.13, 3.14, and 3.15 on Linux, and once more on 3.12 with every runtime dependency at its lowest declared version.
- **Linux (`linux-64`):** supported and tested.
- **macOS (`osx-64` and `osx-arm64`):** supported but untested.
  Both platforms are in the pixi workspace and are solved in `pixi.lock`; no tests run on macOS yet.
  The README and these docs say so until macOS tests are turned on.
- **Windows:** not supported.
  Provsnap has no Windows tests, no Windows path handling, and no promise of support.
- **`linux-aarch64`:** not supported in 0.1.
  It is added later if users ask for it.
- **Portability:** platform-dependent behavior, such as path handling, `os.replace` atomicity, and float formatting, stays POSIX-portable, so turning on macOS tests later needs no redesign.

### Consequences

- Bad: determinism is checked across Python 3.12 to 3.15 on Linux only until macOS tests run.
  The criterion that a recipe locked on Linux and on macOS gives the same snapshot ID is deferred until then.
- Good: the store can assume POSIX paths and atomic renames.
- Risk: a macOS user may meet a bug that no test has caught.
  The docs state that risk rather than imply a guarantee.
- Bad: code may use nothing newer than Python 3.12.
  `ty` checks the code against 3.12, and Ruff targets it.
  PEP 696 defaults and `warnings.deprecated` are not available from the standard library.
- Neutral: the docs build runs on Python 3.14 ([ADR 0048](0048-docs-toolchain.md)), without changing the floor.
- Bad: Windows developers, 58% of respondents to the Python Developers Survey and 49.5% of professional developers in Stack Overflow's, cannot use provsnap as a supported tool.
- Risk: Intel macOS is losing support in the wider ecosystem, so `osx-64` may become hard to solve before we ever test it.
  A failure to solve `pixi.lock` for `osx-64` would show it.

### Confirmation

- `pyproject.toml` declares `requires-python = ">=3.12"` and classifiers for Python 3.12 to 3.15, `Operating System :: POSIX :: Linux`, and `Operating System :: MacOS`.
- `pixi.toml` lists `platforms = ["linux-64", "osx-64", "osx-arm64"]`, and `pixi.lock` is solved for all three.
- `pixi run test-all` runs the tests in the `py312`, `py313`, `py314`, `py315`, and `py312-min` environments, and `pixi run golden-ids` fails unless all five build the same golden lock content and IDs ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)).
  Both run in `pixi run check`, the local gate ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
- `ty.toml` sets `python-version = "3.12"`, and `ruff.toml` sets `target-version = "py312"`.
- The platform table in the README states that macOS is "Supported but untested" and Windows "Not supported".
- Nothing tests macOS yet; the deferred criterion is checked when macOS tests are turned on.

## Pros and Cons of the Options

### A 3.12 Floor, 3.12 to 3.15 Tested on Linux

- Good, because PEP 695 syntax is available, and every supported interpreter is tested.
- Good, because 3.12 is supported upstream until 2028-10, longer than the window of SPEC 0.
- Bad, because it is more conservative than SPEC 0, so we carry 3.12 longer than NumPy and SciPy recommend.
- Bad, because macOS stays untested.

### A 3.13 Floor

It would make PEP 696 type-parameter defaults and `warnings.deprecated` available from the standard library.

- Good, because the code could use those features, and the test matrix would lose one version.
- Good, because SPEC 0 already allows dropping 3.12.
- Bad, because it would narrow provsnap's reach into environments, such as some in pharmaceutical companies, that lag on Python versions.
- Neutral, because the 3.12 floor already has PEP 695, the feature we chose it for.

### Testing Only the Ends of the Range

Test Python 3.12 and 3.15 only.

- Good, because the matrix halves.
- Bad, because a change in 3.13 or 3.14 that touches determinism, such as the 3.13 gzip header change or the 3.14 `mtime` default, would be caught only indirectly.

### Mac Tests in CI

Run the tests on macOS, on every push, on `dev` only, or nightly.

- Good, because the deferred Linux-against-macOS criterion could be checked.
- Bad, because on a private repository macOS minutes bill at about ten times the Linux rate, and we chose no macOS in CI for now.
- Neutral, because standard runners are free once the repository is public, which changes the cost and leaves today's decision as it is.

### Windows Support

- Good, because Windows was used by 58% of respondents to the Python Developers Survey and 49.5% of professional developers in Stack Overflow's.
- Bad, because the store's atomic renames, POSIX paths, and our mutation tester's `fork` would all need Windows equivalents and tests.
- Bad, because our first design scoped it out, with no Windows CI, no Windows path handling, and no promise of support.

### Support for `linux-aarch64` in 0.1

- Good, because AArch64 Linux is a CPython Tier 1 platform, used in cloud and high-performance computing (HPC), and conda-forge builds Python for it.
- Bad, because it adds a platform to solve and test before any user has asked for it.
- Neutral, because it is deferred, not refused: it is added later if users ask for it.

## Open Questions and Further Research

- Whether Linux and macOS give the same snapshot ID for the same recipe.
  It is the deferred criterion; we would find out by running the golden-lock comparison on macOS, either on a local Mac or in CI once the repository is public and standard runners are free.
  (research priority: high)
- Whether to keep `osx-64` at all.
  Homebrew has moved Intel macOS to Tier 3 and CPython lists it at Tier 2, while conda-forge still builds it.
  We would watch conda-forge's announcements and the share of Intel Macs among early users.
  (research priority: medium)
- Whether `linux-aarch64` should arrive before users ask, now that `arm64` runners are available to private repositories at $0.005 a minute.
  AArch64 Linux also runs on AWS Graviton, which Arm, a vendor, says has been more than half of new AWS CPU capacity ([Arm newsroom, 2025-12-04](https://newsroom.arm.com/blog/arm-converged-ai-data-center-aws-graviton5)), and on HPC systems such as JUPITER.
  We would find out from early users and from conda-forge availability of our dependencies on `linux-aarch64`. .
  (research priority: medium)

- Whether Windows users can run provsnap under WSL, which is Linux, without our support; we have not tested it.
  (research priority: low)
- When to raise the floor to 3.13.
  SPEC 0 already recommends dropping 3.12; CPython supports it until 2028-10.
  A survey of the Python versions used by our first users would decide it.
  (research priority: medium)
- Whether our mutation-testing pin should move to mutmut 3.9, which runs on Windows; it does not change this decision, since Windows stays unsupported.
  (research priority: low)

## Related Decisions

- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of, and the scope of the determinism criterion.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the pixi environments, one per Python version, and the lowest-dependency environment.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): `ty` checks the code against Python 3.12.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): mutation testing with mutmut, which relies on `fork`.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gate that runs the tests on every supported version.
- [ADR 0048](0048-docs-toolchain.md): the docs build on Python 3.14.
- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, in which Windows is not planned.

## References

1. [os: Miscellaneous operating system interfaces](https://docs.python.org/3/library/os.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
2. [mutmut README at 3.8.1](https://raw.githubusercontent.com/boxed/mutmut/3.8.1/README.rst).
   mutmut project, tag 3.8.1.
   Accessed 2026-11-28.
3. [mutmut changelog (`HISTORY.rst`)](https://raw.githubusercontent.com/boxed/mutmut/main/HISTORY.rst).
   mutmut project, entry 3.9.0.
   Accessed 2026-11-28.
4. [Python docs, `gzip` module](https://docs.python.org/3/library/gzip.html).
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-28.
5. [What's New in Python 3.14](https://docs.python.org/3/whatsnew/3.14.html).
   Python Software Foundation.
   Accessed 2026-11-28.
6. [PEP 602: Annual Release Cycle for Python](https://peps.python.org/pep-0602/).
   Łukasz Langa, Python Software Foundation, last modified 2024-05-28.
   Accessed 2026-11-28.
7. [Status of Python versions](https://devguide.python.org/versions/).
   Python Developer's Guide, Python Software Foundation.
   Accessed 2026-11-28.
8. [PEP 790: Python 3.15 Release Schedule](https://peps.python.org/pep-0790/).
   Hugo van Kemenade, Python Software Foundation, last modified 2026-11-18.
   Accessed 2026-11-28.
9. [SPEC 0: Minimum Supported Dependencies](https://scientific-python.org/specs/spec-0000/).
   Scientific Python, undated.
   Accessed 2026-11-28.
10. [NEP 29: Recommend Python and NumPy version support as a community policy standard](https://numpy.org/neps/nep-0029-deprecation_policy.html).
    NumPy, created 2019-07-13.
    Accessed 2026-11-28.
11. [PEP 695: Type Parameter Syntax](https://peps.python.org/pep-0695/).
    Eric Traut, Python Software Foundation, Python 3.12.
    Accessed 2026-11-28.
12. [What's New in Python 3.12](https://docs.python.org/3/whatsnew/3.12.html).
    Python Software Foundation.
    Accessed 2026-11-28.
13. [PEP 696: Type Defaults for Type Parameters](https://peps.python.org/pep-0696/).
    James Hilton-Balfe, Python Software Foundation, Python 3.13.
    Accessed 2026-11-28.
14. [PEP 702: Marking deprecations using the type system](https://peps.python.org/pep-0702/).
    Python Software Foundation, Python 3.13.
    Accessed 2026-11-28.
15. [PEP 11: CPython platform support](https://peps.python.org/pep-0011/).
    Python Software Foundation, last modified 2026-10-31.
    Accessed 2026-11-28.
16. [How to enable additional architectures](https://conda-forge.org/docs/how-to/advanced/enable-archs/).
    conda-forge, last updated 2026-11-16.
    Accessed 2026-11-28.
17. [conda-forge `python` package](https://api.anaconda.org/package/conda-forge/python).
    anaconda.org API, version 3.15.2.
    Accessed 2026-11-28.
18. [Bumping Minimum MacOS version to 11.0](https://conda-forge.org/news/2026/02/06/macOS-11/).
    conda-forge, 2026-02-06.
    Accessed 2026-11-28.
19. [conda-forge news](https://conda-forge.org/news/).
    conda-forge.
    Accessed 2026-11-28.
20. [Homebrew 5.0.0](https://brew.sh/2025/11/12/homebrew-5.0.0/).
    Homebrew, 2025-11-12.
    Accessed 2026-11-28.
21. [Pixi Manifest](https://pixi.sh/latest/reference/pixi_manifest/).
    prefix.dev, pixi documentation.
    Accessed 2026-11-28.
22. [Multi Platform](https://pixi.sh/latest/workspace/multi_platform_configuration/).
    prefix.dev, pixi documentation.
    Accessed 2026-11-28.
23. [Python Developers Survey 2024 Results](https://lp.jetbrains.com/python-developers-survey-2024/).
    Python Software Foundation and JetBrains, responses collected October to November 2024.
    Accessed 2026-11-28.
24. [Stack Overflow Developer Survey 2025: Technology](https://survey.stackoverflow.co/2025/technology/).
    Stack Overflow, 2025.
    Accessed 2026-11-28.
25. [How Arm is redefining compute through the converged AI data center](https://newsroom.arm.com/blog/arm-converged-ai-data-center-aws-graviton5).
    Arm Newsroom, 2025-12-04.
    Accessed 2026-11-28.
26. [NVIDIA Grace Hopper Superchip Powers JUPITER, Defining a New Class of Supercomputers to Propel AI for Scientific Discovery](https://nvidianews.nvidia.com/news/nvidia-grace-hopper-superchip-powers-jupiter-defining-a-new-class-of-supercomputers-to-propel-ai-for-scientific-discovery).
    NVIDIA Newsroom, 2023-11-13.
    Accessed 2026-11-28.
27. [Actions runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing).
    GitHub Docs, undated.
    Accessed 2026-11-28.
28. [How use of GitHub Actions is measured](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
    GitHub Docs, undated.
    Accessed 2026-11-28.
29. [Arm64 standard runners are now available in private repositories](https://github.blog/changelog/2026-01-29-arm64-standard-runners-are-now-available-in-private-repositories).
    GitHub Changelog, 2026-01-29.
    Accessed 2026-11-28.
