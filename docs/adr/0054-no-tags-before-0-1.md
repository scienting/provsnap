# ADR 0054: No Git Tags Before 0.1

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

The repository has no git tags of any kind until the 0.1 release.
Every build before then gets a development version from `hatch-vcs`, such as `0.1.devN+g<sha>`, which names the commit the build came from.
A milestone ends in a frozen `batch/mN` branch and its merge into `main`, not in a tagged prerelease.
Release tags set the version from 0.1 on, and it follows semantic versioning.
We chose no tags because a milestone now ends in a frozen review batch and its merge, not in a release, and because nothing is published before 0.1.
A third reason is that a tag would set the version that `hatch-vcs` derives for every later build.

## Context and Problem Statement

`hatch-vcs` derives the version of provsnap from git tags ([ADR 0039](0039-toolchain-pixi-hatchling-ruff.md)).
It is a frontend to setuptools-scm for the hatchling build backend.
The default scheme of setuptools-scm gives a commit at some distance from the last tag the version `{next_version}.dev{distance}+{scm letter}{revision hash}`, such as `1.2.4.dev4+g1a2b3c4d5` ([setuptools-scm usage](https://setuptools-scm.readthedocs.io/en/latest/usage/)).
The `fallback-version` option of `hatch-vcs` is "The version that will be used if no other method for detecting the version is successful", and without one, "unsuccessful version detection will raise an error" ([`hatch-vcs`](https://github.com/ofek/hatch-vcs)).
Our builds, with no tag at all, report versions such as `0.1.dev15+g2b11709b3`, as the environments that pixi installs from our checkout show.

Our first plan ended each milestone in a tagged prerelease, `0.1.0a1` onward, so that there was always something installable.
That plan needed the release workflow, which builds and publishes from a `v*` tag ([ADR 0055](0055-releases-through-trusted-publishing.md)), and we never run it before the 0.1 release; the repository stays private until 0.1 as well.

A tag for each milestone is not a casual marker.
Git's own documentation says that "Git does **not** (and it should not) change tags behind users back" and that "people MUST be able to trust their tag-names".
It adds that "Annotated tags are meant for release while lightweight tags are meant for private or temporary object labels" ([git-tag](https://git-scm.com/docs/git-tag)).
A tag pushed for a milestone that was never released would be a release name with no release behind it, and it would also change the version that `hatch-vcs` derives for every later commit.

## Decision Drivers

- No version name suggests a release that does not exist.
- Every build names the commit it was built from.
- A build made outside a git checkout fails the smoke test visibly instead of shipping as `0.0`, and a continuous integration (CI) build sees the full history.
- A milestone's state is fixed and reviewable without a tag.
- The first public version follows a standard versioning scheme that users and tools understand.
- No published artifact exists before the first release.

## Prior Art and Market

- **Semantic Versioning (SemVer) 2.0.0:** "Major version zero (`0.y.z`) is for initial development.
  Anything MAY change at any time", and "Version 1.0.0 defines the public API"; its FAQ advises: "The simplest thing to do is start your initial development release at 0.1.0" ([SemVer 2.0.0](https://semver.org/)).
- **Python Enhancement Proposal (PEP) 440 versions:** A version with a `.devN` segment, which we call a development version, is a "developmental release", ordered "immediately before the corresponding release", and development releases count as a type of prerelease.
  A local version label follows a `+`, and "As the Python Package Index is intended solely for indexing and hosting upstream projects, it MUST NOT allow the use of local version identifiers" ([Version specifiers](https://packaging.python.org/en/latest/specifications/version-specifiers/)).
  A version such as `0.1.devN+g<sha>` sorts before `0.1` under those rules, and PyPI could never accept its local part.
- **Version schemes of setuptools-scm:** The default, `guess-next-dev`, "Automatically guesses the next development version", and `no-guess-dev` "just adds `.post1.devN`".
  The `only-version` scheme uses the tag as given, so the "version is no longer pseudo unique per commit".
  The local scheme `no-local-version` "Omits local version, useful e.g. because PyPI does not support it" ([setuptools-scm extending](https://setuptools-scm.readthedocs.io/en/latest/extending/)).
- **Shallow checkouts:** The `actions/checkout` action fetches "Only a single commit" by default; "Set `fetch-depth: 0` to fetch all history for all branches and tags" ([actions/checkout](https://github.com/actions/checkout)).
  A tool that counts commits since a tag needs that history.
- **Tagging practice:** Git's advice on a wrong tag that has already been pushed is "Just admit you screwed up, and use a different name" ([git-tag](https://git-scm.com/docs/git-tag)).
  In our reading, that advice means a tag is best kept for what we mean to release.

| Approach | Version before the first release | What freezes a milestone | Installable artifact per milestone |
| --- | --- | --- | --- |
| Tagged prereleases (first plan) | `0.1.0a1`, `0.1.0a2`, and so on | the tag | yes, published |
| Lightweight tags for batches | development version after the tag | the tag | no |
| Hard-coded version string | whatever the file says | nothing | no |
| Our approach | `0.1.devN+g<sha>` | the `batch/mN` branch | no |

For the researchers and companies who will depend on provsnap, the first installable version is 0.1, and no earlier name on PyPI or in the repository suggests otherwise.

## Considered Options

1. No tags of any kind before 0.1, with development versions from `hatch-vcs` and batches frozen as branches (chosen).
2. A tagged prerelease at the end of each milestone, as first planned.
3. Tags to mark review batches, with no release.

## Decision Outcome

Chosen option: no tags before 0.1, because it keeps every release name for a real release and gives every build a version that names its commit.
It also freezes milestones with branches, which can take the review fixes that a frozen batch may need ([ADR 0051](0051-branches-review-batches-and-merges.md)).

### Rules

- The repository has no git tags until the 0.1 release.
- `hatch-vcs` derives a development version such as `0.1.devN+g<sha>` for every build before then, and that version names the commit the build came from.
- `hatch.toml` sets `fallback-version = "0.0"` for a build made outside a git checkout.
  The install smoke test in `pixi run check` fails if an installed artifact reports that fallback.
- The CI and release workflows check out the full history (`fetch-depth: 0`), so `hatch-vcs` sees every commit and tag.
- A milestone ends in a review batch, frozen as a `batch/mN` branch, and in its merge into `main` ([ADR 0051](0051-branches-review-batches-and-merges.md)).
  It does not end in a tagged prerelease.
- The package follows semantic versioning from the 0.1 release on, and its version comes from the release tags.

### Consequences

- Good: no version name exists for a release that did not happen, and no tag needs to be moved or withdrawn before 0.1.
- Good: every build before 0.1 carries a version that names its commit, which makes a bug report traceable to the exact source.
- Good: a build made outside a git checkout fails the smoke test instead of shipping as `0.0`.
- Neutral: the smoke test does not catch a shallow checkout, where `hatch-vcs` still derives a development version from only the commits it can see.
  The full-history checkout (`fetch-depth: 0`) in the workflows guards against that case.
- Bad: no milestone produces a published, installable prerelease.
  A milestone's state is its `batch/mN` branch, and anyone who wants to try it builds it from that branch.
- Bad: review batches are frozen with branches, because we use no tags before 0.1.
  A branch can move, so its freeze depends on our process, not on git.
- Neutral: no test compares the installed version with a tag, because an editable install keeps the version it had when it was installed ([ADR 0039](0039-toolchain-pixi-hatchling-ruff.md)).
  The contributing guide, `CONTRIBUTING.md`, tells developers to run `pixi reinstall provsnap` to refresh it.
- Risk: a tag pushed by mistake before 0.1 would change the derived version of every later build.
  We would see it only by reading the version that `pixi run check` prints in its smoke installs; no test fails on it.

### Confirmation

- `hatch.toml` sets `source = "vcs"` and `fallback-version = "0.0"`.
- The `_smoke` task in `pixi.toml` asserts that the installed version is not `"0.0"`, and `tests/unit/test_package.py` checks that `__version__` is a valid PEP 440 version and not the fallback.
- `.github/workflows/ci.yml`, `release.yml`, and `weekly.yml` check out with `fetch-depth: 0`.
- Our review checks that the repository has no tags: `git tag --list` prints nothing before 0.1.
  No automated test checks it.

## Pros and Cons of the Options

### No Tags Before 0.1 (Chosen)

Use development versions from `hatch-vcs` until the first release, and freeze each milestone as a branch.

- Good, because every release name stays reserved for a real release.
- Good, because each build's version names its commit.
- Bad, because there is nothing installable from an index before 0.1.
- Neutral, because the first tag, at 0.1, also sets the base from which later development versions are computed.

### A Tagged Prerelease at the End of Each Milestone, as First Planned

Tag `0.1.0a1`, `0.1.0a2`, and so on, and publish each one, so that there is always something installable.

- Good, because users could install and try each milestone from an index.
- Good, because the release workflow would be exercised early and often.
- Bad, because the release workflow never runs before 0.1 ([ADR 0055](0055-releases-through-trusted-publishing.md)), so the prereleases could not be published as planned.
- Bad, because a published prerelease of a design not yet reviewed invites users to depend on behavior that may change before 0.1.
  We chose to end each milestone in a review batch and its merge instead.

### Tags to Mark Review Batches Without a Release

Push a lightweight or annotated tag at each batch commit, without publishing anything.

- Good, because a tag cannot move as easily as a branch.
- Bad, because `hatch-vcs` would derive later versions from those tags, so builds would carry version numbers of releases that were never made.
- Bad, because a frozen batch may still gain review fixes before its merge, which a tag cannot take.
  We chose no tags of any kind before 0.1, and we mark batches with branches.

## Open Questions and Further Research

- Which version scheme and tag pattern to use after 0.1.
  The default `guess-next-dev` gives a commit after `v0.1.0` the version `0.1.1.devN`, while the next planned release under SemVer's `0.y.z` practice may be `0.2.0`.
  The setuptools-scm project offers other schemes for that case ([setuptools-scm extending](https://setuptools-scm.readthedocs.io/en/latest/extending/)).
  We would find out by building from a test tag in a scratch clone and comparing the derived versions under each scheme (research priority: low).
- How to write prereleases after 0.1, since SemVer and PEP 440 spell them differently, and PyPI accepts only PEP 440 forms ([SemVer 2.0.0](https://semver.org/); [Version specifiers](https://packaging.python.org/en/latest/specifications/version-specifiers/)).
  We would settle it when the first prerelease is planned (research priority: low).
- Whether release tags should be signed, and whether GitHub's tag protection should be set when the repository goes public, so that a release tag cannot be moved or deleted.
  That question bears on trust in the release name, which git treats as a security matter ([git-tag](https://git-scm.com/docs/git-tag)).
  We would study GitHub's tag rule sets and the signing options of git when we prepare 0.1 (research priority: medium).
- Whether `0.1.devN` versions should be offered to early users from a non-index channel, such as a wheel attached to a batch review, so that partners can try a milestone without building it (research priority: low).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): hatchling with `hatch-vcs`, which derives the version from git.
- [ADR 0051](0051-branches-review-batches-and-merges.md): batches are frozen as `batch/mN` branches, because tags wait for 0.1.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): M0's exit criterion no longer ends in a tagged build.
- [ADR 0053](0053-commit-messages-and-changelog.md): changelog entries stay under `Unreleased` until the first tag.
- [ADR 0055](0055-releases-through-trusted-publishing.md): the release workflow publishes from a `v*` tag, and only from 0.1 on.

## References

1. [hatch-vcs](https://github.com/ofek/hatch-vcs).
   Ofek Lev and contributors, repository README.
   Accessed 2026-11-28.
2. [setuptools-scm: usage](https://setuptools-scm.readthedocs.io/en/latest/usage/).
   setuptools-scm project, latest documentation.
   Accessed 2026-11-28.
3. [setuptools-scm: extending](https://setuptools-scm.readthedocs.io/en/latest/extending/).
   setuptools-scm project, latest documentation.
   Accessed 2026-11-28.
4. [git-tag](https://git-scm.com/docs/git-tag).
   The Git Project, current manual page.
   Accessed 2026-11-28.
5. [Semantic Versioning 2.0.0](https://semver.org/).
   Tom Preston-Werner, 2.0.0.
   Accessed 2026-11-28.
6. [Version specifiers](https://packaging.python.org/en/latest/specifications/version-specifiers/).
   Python Packaging Authority, from PEP 440.
   Accessed 2026-11-28.
7. [actions/checkout](https://github.com/actions/checkout).
   GitHub, repository README.
   Accessed 2026-11-28.
